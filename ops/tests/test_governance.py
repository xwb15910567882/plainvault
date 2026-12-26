"""Unit and counterexample tests for V1.0-04 P1 governance commands (Codex counterexample F)."""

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
from ops.governance import run_check_skills, run_conflicts, run_init, run_triage_preview  # noqa: E402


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


class GovernanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = _make_work_root()
        self.addCleanup(_cleanup_work_root, self.work)
        self.vault = self.work / "vault"
        shutil.copytree(REPO_ROOT / "vault", self.vault)

    def test_triage_preview_hold_rules_and_readonly(self) -> None:
        inbox = self.vault / "inbox"
        target_dir = self.vault / "projects" / "community" / "drafts"
        # Clean out sample files in isolated copy to test deterministic items
        for p in list(inbox.iterdir()):
            if p.name != "README.md":
                p.unlink()

        (inbox / "clean.md").write_text("普通虚构草稿，无敏感内容。", encoding="utf-8")
        (inbox / "deadline-check-draft.md").write_text("重名文件演示。", encoding="utf-8")
        (inbox / "referenced.md").write_text("被引用文件演示。", encoding="utf-8")
        (inbox / "secret.md").write_text("包含假令牌 FAKE_TOKEN_DEMO_0001。", encoding="utf-8")
        ref_file = self.vault / "AI-INDEX.md"
        ref_file.write_text(ref_file.read_text(encoding="utf-8") + "\n<!-- referenced.md -->\n", encoding="utf-8")

        before_names = sorted(p.name for p in inbox.iterdir())

        # Missing target-dir -> DESTINATION_UNKNOWN
        p0, c0 = run_triage_preview(str(self.vault))
        self.assertEqual(c0, 0)
        self.assertEqual(p0["status"], WARN)
        self.assertFalse(p0["can_move"])
        self.assertTrue(all(it["reason"] in ("DESTINATION_UNKNOWN", "SENSITIVE_CONTENT") for it in p0["items"]))

        # Missing ref-scope -> REF_SCOPE_INCOMPLETE for non-conflicting clean file
        p1, c1 = run_triage_preview(str(self.vault), target_dir_rel="projects/community/drafts")
        self.assertEqual(c1, 0)
        self.assertEqual(p1["status"], WARN)
        reasons1 = [it["reason"] for it in p1["items"]]
        self.assertIn("NAME_CONFLICT", reasons1)
        self.assertIn("SENSITIVE_CONTENT", reasons1)
        self.assertIn("REF_SCOPE_INCOMPLETE", reasons1)

        # Full parameters -> clean candidate + 3 HOLD reasons
        p2, c2 = run_triage_preview(
            str(self.vault),
            target_dir_rel="projects/community/drafts",
            ref_scope_rels=["AI-INDEX.md"],
        )
        self.assertEqual(c2, 0)
        self.assertEqual(p2["status"], WARN)
        self.assertEqual(p2["counts"]["total"], 4)
        self.assertEqual(p2["counts"]["review_candidate"], 1)
        self.assertEqual(p2["counts"]["hold"], 3)
        reasons2 = {it["reason"] for it in p2["items"]}
        self.assertEqual(
            reasons2,
            {"READY_FOR_HUMAN_REVIEW", "NAME_CONFLICT", "REFERENCED_IN_SCOPE", "SENSITIVE_CONTENT"},
        )
        self.assertNotIn("FAKE_TOKEN_DEMO_0001", json.dumps(p2))
        self.assertNotIn("secret.md", json.dumps(p2))
        # Zero file movement
        self.assertEqual(sorted(p.name for p in inbox.iterdir()), before_names)

        # Forbid personal/ directory
        pp, cp = run_triage_preview(str(self.vault), inbox_rel="personal")
        self.assertEqual(cp, 1)
        self.assertEqual(pp["reason"], "PERSONAL_DIR_FORBIDDEN")

    def test_conflicts_detects_new_and_respects_external_ignore_without_reading_bodies(self) -> None:
        # Clean state -> PASS
        p0, c0 = run_conflicts(str(self.vault))
        self.assertEqual(c0, 0)
        self.assertEqual(p0["status"], PASS)
        self.assertEqual(p0["reason"], "NO_CONFLICTS_IN_SCOPE")

        # Add historical and new conflict files
        hist = self.vault / "notes.sync-conflict-20260101-AAA.md"
        newc = self.vault / "notes.sync-conflict-20260102-BBB.md"
        hist.write_text("do not read body", encoding="utf-8")
        newc.write_text("do not read body", encoding="utf-8")
        ignore_file = self.work / "known-conflicts.txt"
        ignore_file.write_text("# historical\nnotes.sync-conflict-20260101-AAA.md\n", encoding="utf-8")

        with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("must not read vault file bodies")) as m_read:
            # Verify ignore file is read via separate path? Actually ignore_file also uses read_bytes, so test without ignore_file first
            p1, c1 = run_conflicts(str(self.vault))
            self.assertEqual(c1, 0)
            self.assertEqual(p1["status"], WARN)
            self.assertEqual(p1["reason"], "SYNC_CONFLICT_DETECTED")
            self.assertEqual(p1["counts"]["new_conflicts"], 2)
            self.assertEqual(m_read.call_count, 0)

        p2, c2 = run_conflicts(str(self.vault), ignore_file=str(ignore_file))
        self.assertEqual(c2, 0)
        self.assertEqual(p2["status"], WARN)
        self.assertEqual(p2["counts"]["known_historical"], 1)
        self.assertEqual(p2["counts"]["new_conflicts"], 1)
        self.assertNotIn("notes.sync-conflict", json.dumps(p2))

        # Ignore file inside vault rejected
        inner_ig = self.vault / "ig.txt"
        inner_ig.write_text("", encoding="utf-8")
        pi, ci = run_conflicts(str(self.vault), ignore_file=str(inner_ig))
        self.assertEqual(ci, 1)
        self.assertEqual(pi["reason"], "UNSAFE_IGNORE_FILE")

    def test_check_skills_real_index_and_tamper_rejection(self) -> None:
        # Real repository root SKILLS-INDEX.md passes
        proc = _run_cli("check-skills", "--root", str(REPO_ROOT))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], PASS)
        self.assertTrue(payload["placement_verified"])
        self.assertEqual(payload["loaded_in_client"], UNKNOWN)
        self.assertEqual(payload["permissions_granted"], UNKNOWN)
        self.assertEqual(payload["counts"]["verified"], 2)

        # Isolated copy: tamper 1 byte -> SKILL_CHECKSUM_MISMATCH
        pkg = self.work / "pkg-copy"
        pkg.mkdir()
        shutil.copy2(REPO_ROOT / "SKILLS-INDEX.md", pkg / "SKILLS-INDEX.md")
        shutil.copytree(REPO_ROOT / "skills", pkg / "skills")
        sk_file = pkg / "skills" / "knowledge-system-workflow" / "SKILL.md"
        sk_file.write_bytes(sk_file.read_bytes() + b"\n")
        pm, cm = run_check_skills(str(pkg))
        self.assertEqual(cm, 1)
        self.assertEqual(pm["reason"], "SKILL_CHECKSUM_MISMATCH")
        self.assertFalse(pm["placement_verified"])

        # Missing required metadata -> SKILL_METADATA_INCOMPLETE
        (pkg / "SKILLS-INDEX.md").write_text("## bad\n\n- name: bad\n- path: skills/a.md\n", encoding="utf-8")
        pi, ci = run_check_skills(str(pkg))
        self.assertEqual(ci, 1)
        self.assertEqual(pi["reason"], "SKILL_METADATA_INCOMPLETE")

    def test_triage_preview_windows_case_urlencoded_and_wikilink_refs(self) -> None:
        inbox = self.vault / "inbox"
        target_dir = self.vault / "projects" / "community" / "drafts"
        for p in list(inbox.iterdir()):
            if p.name != "README.md":
                p.unlink()

        (target_dir / "demo.md").write_text("existing lowercase file", encoding="utf-8")
        (inbox / "Demo.md").write_text("case collision draft", encoding="utf-8")
        (inbox / "CaseRef.md").write_text("case-different ref draft", encoding="utf-8")
        (inbox / "my note.md").write_text("urlencoded space ref draft", encoding="utf-8")
        (inbox / "wiki item.md").write_text("wikilink ref draft", encoding="utf-8")
        (inbox / "clean-ok.md").write_text("clean unreferenced draft", encoding="utf-8")

        ref_file = self.vault / "AI-INDEX.md"
        ref_file.write_text(
            ref_file.read_text(encoding="utf-8")
            + "\n- caseref.md\n- [link](inbox/my%20note.md)\n- [[wiki item]]\n",
            encoding="utf-8",
        )
        p, code = run_triage_preview(
            str(self.vault),
            target_dir_rel="projects/community/drafts",
            ref_scope_rels=["AI-INDEX.md"],
        )
        self.assertEqual(code, 0)
        self.assertEqual(p["status"], WARN)
        self.assertFalse(p["can_move"])
        self.assertEqual(p["counts"]["total"], 5)
        self.assertEqual(p["counts"]["review_candidate"], 1)
        self.assertEqual(p["counts"]["hold"], 4)
        reasons = [it["reason"] for it in p["items"]]
        self.assertEqual(reasons.count("NAME_CONFLICT"), 1)
        self.assertEqual(reasons.count("REFERENCED_IN_SCOPE"), 3)
        self.assertEqual(reasons.count("READY_FOR_HUMAN_REVIEW"), 1)

    def test_check_skills_rejects_non_skill_path_mismatch_and_duplicate(self) -> None:
        import hashlib

        pkg = self.work / "pkg-skill-neg"
        pkg.mkdir()
        (pkg / "vault").mkdir()
        note = pkg / "vault" / "refs.md"
        note_bytes = b"# not a skill\n"
        note.write_bytes(note_bytes)
        note_sha = hashlib.sha256(note_bytes).hexdigest().upper()

        # 1) Arbitrary note under vault/ with matching SHA-256 -> SKILL_PATH_INVALID
        (pkg / "SKILLS-INDEX.md").write_text(
            "## refs\n\n- name: refs\n- version: 1.0\n- license: MIT\n"
            f"- path: vault/refs.md\n- checksum: {note_sha}\n",
            encoding="utf-8",
        )
        p1, c1 = run_check_skills(str(pkg))
        self.assertEqual(c1, 1)
        self.assertEqual(p1["reason"], "SKILL_PATH_INVALID")
        self.assertEqual(p1["counts"]["verified"], 0)
        self.assertFalse(p1["placement_verified"])

        # 2) Wrong filename inside skills/<dir>/ -> SKILL_PATH_INVALID
        sk_dir = pkg / "skills" / "demo-skill"
        sk_dir.mkdir(parents=True)
        wrong_file = sk_dir / "README.md"
        wrong_file.write_bytes(note_bytes)
        (pkg / "SKILLS-INDEX.md").write_text(
            "## demo-skill\n\n- name: demo-skill\n- version: 1.0\n- license: MIT\n"
            f"- path: skills/demo-skill/README.md\n- checksum: {note_sha}\n",
            encoding="utf-8",
        )
        p2, c2 = run_check_skills(str(pkg))
        self.assertEqual(c2, 1)
        self.assertEqual(p2["reason"], "SKILL_PATH_INVALID")

        # 3) Mismatched name vs directory -> SKILL_NAME_MISMATCH
        valid_skill = sk_dir / "SKILL.md"
        valid_skill.write_bytes(note_bytes)
        (pkg / "SKILLS-INDEX.md").write_text(
            "## other\n\n- name: other\n- version: 1.0\n- license: MIT\n"
            f"- path: skills/demo-skill/SKILL.md\n- checksum: {note_sha}\n",
            encoding="utf-8",
        )
        p3, c3 = run_check_skills(str(pkg))
        self.assertEqual(c3, 1)
        self.assertEqual(p3["reason"], "SKILL_NAME_MISMATCH")

        # 4) Duplicate entry -> SKILL_DUPLICATE_ENTRY
        (pkg / "SKILLS-INDEX.md").write_text(
            "## demo-skill\n\n- name: demo-skill\n- version: 1.0\n- license: MIT\n"
            f"- path: skills/demo-skill/SKILL.md\n- checksum: {note_sha}\n\n"
            "## demo-skill\n\n- name: demo-skill\n- version: 1.0\n- license: MIT\n"
            f"- path: skills/demo-skill/SKILL.md\n- checksum: {note_sha}\n",
            encoding="utf-8",
        )
        p4, c4 = run_check_skills(str(pkg))
        self.assertEqual(c4, 1)
        self.assertEqual(p4["reason"], "SKILL_DUPLICATE_ENTRY")

    def test_init_manifest_excludes_extra_files_and_handles_missing_unreadable(self) -> None:
        from ops import governance

        pkg_src = self.work / "pkg-manifest"
        pkg_src.mkdir()
        shutil.copy2(REPO_ROOT / "SKILLS-INDEX.md", pkg_src / "SKILLS-INDEX.md")
        shutil.copytree(REPO_ROOT / "vault", pkg_src / "vault")
        shutil.copytree(REPO_ROOT / "skills", pkg_src / "skills")
        # Inject non-manifest personal file and hidden client config
        (pkg_src / "vault" / "personal" / "extra.md").write_text("private extra", encoding="utf-8")
        obs = pkg_src / "vault" / ".obsidian"
        obs.mkdir()
        (obs / "app.json").write_text('{"local": true}', encoding="utf-8")

        target_ok = self.work / "manifest-target"
        target_ok.mkdir()
        p_ok, c_ok = run_init(str(target_ok), package_root=pkg_src)
        self.assertEqual(c_ok, 0, p_ok)
        self.assertEqual(p_ok["counts"]["files_created"], len(governance._INIT_MANIFEST))
        self.assertEqual(p_ok["counts"]["verified"], len(governance._INIT_MANIFEST))
        self.assertEqual(p_ok["partial_state"], "NONE")
        self.assertFalse((target_ok / "vault" / "personal" / "extra.md").exists())
        self.assertFalse((target_ok / "vault" / ".obsidian").exists())

        # Missing required manifest file -> zero files written in target
        (pkg_src / "vault" / "AI-POLICY.md").unlink()
        target_miss = self.work / "manifest-miss"
        target_miss.mkdir()
        p_miss, c_miss = run_init(str(target_miss), package_root=pkg_src)
        self.assertEqual(c_miss, 1)
        self.assertEqual(p_miss["reason"], "SOURCE_TEMPLATE_MISSING")
        self.assertEqual(p_miss["counts"]["files_created"], 0)
        self.assertEqual(p_miss["partial_state"], "CLEAN")
        self.assertEqual(list(target_miss.iterdir()), [])

        # Unreadable source file -> zero files written and no path leakage
        (pkg_src / "vault" / "AI-POLICY.md").write_text("# restored\n", encoding="utf-8")
        target_unr = self.work / "manifest-unr"
        target_unr.mkdir()
        with mock.patch.object(governance, "_read_regular_bytes", return_value=(None, "UNREADABLE_FILE")):
            p_unr, c_unr = run_init(str(target_unr), package_root=pkg_src)
        self.assertEqual(c_unr, 1)
        self.assertEqual(p_unr["reason"], "SOURCE_TEMPLATE_UNREADABLE")
        self.assertEqual(p_unr["counts"]["files_created"], 0)
        self.assertEqual(p_unr["partial_state"], "CLEAN")
        self.assertNotIn(str(pkg_src), json.dumps(p_unr))
        self.assertEqual(list(target_unr.iterdir()), [])

        # Unreadable target directory -> UNKNOWN / UNREADABLE_DIR
        target_dir_unr = self.work / "target-unr"
        target_dir_unr.mkdir()
        with mock.patch("os.scandir", side_effect=PermissionError("denied")):
            p_du, c_du = run_init(str(target_dir_unr), package_root=pkg_src)
        self.assertEqual(c_du, 1)
        self.assertEqual(p_du["status"], UNKNOWN)
        self.assertEqual(p_du["reason"], "UNREADABLE_DIR")

        # Partial write failure -> MANUAL_CLEANUP_REQUIRED
        target_part = self.work / "manifest-part"
        target_part.mkdir()
        real_open = Path.open
        write_calls = {"n": 0}

        def fail_second_xb(self_path, mode="r", *args, **kwargs):
            if mode == "xb":
                write_calls["n"] += 1
                if write_calls["n"] >= 2:
                    raise OSError("disk full")
            return real_open(self_path, mode, *args, **kwargs)

        with mock.patch.object(Path, "open", fail_second_xb):
            p_pt, c_pt = run_init(str(target_part), package_root=pkg_src)
        self.assertEqual(c_pt, 1)
        self.assertEqual(p_pt["reason"], "INIT_WRITE_FAILED")
        self.assertEqual(p_pt["counts"]["files_created"], 1)
        self.assertEqual(p_pt["partial_state"], "MANUAL_CLEANUP_REQUIRED")

        # First-file os.fsync failure after exclusive open -> files_created=1, verified=0, MANUAL_CLEANUP_REQUIRED
        target_fsync = self.work / "manifest-first-fsync"
        target_fsync.mkdir()
        with mock.patch("os.fsync", side_effect=OSError("first fsync failed")):
            p_fs, c_fs = run_init(str(target_fsync), package_root=pkg_src)
        self.assertEqual(c_fs, 1)
        self.assertEqual(p_fs["status"], FAIL)
        self.assertEqual(p_fs["reason"], "INIT_WRITE_FAILED")
        self.assertEqual(p_fs["counts"], {"files_created": 1, "verified": 0})
        self.assertEqual(p_fs["partial_state"], "MANUAL_CLEANUP_REQUIRED")
        self.assertNotIn("No files were created.", p_fs.get("note", ""))
        self.assertTrue((target_fsync / "SKILLS-INDEX.md").is_file())

        # First-file pre-creation open("xb") failure -> files_created=0, verified=0, CLEAN, target empty
        target_preopen = self.work / "manifest-preopen"
        target_preopen.mkdir()

        def fail_first_xb(self_path, mode="r", *args, **kwargs):
            if mode == "xb":
                raise PermissionError("cannot create")
            return real_open(self_path, mode, *args, **kwargs)

        with mock.patch.object(Path, "open", fail_first_xb):
            p_po, c_po = run_init(str(target_preopen), package_root=pkg_src)
        self.assertEqual(c_po, 1)
        self.assertEqual(p_po["status"], FAIL)
        self.assertEqual(p_po["reason"], "INIT_WRITE_FAILED")
        self.assertEqual(p_po["counts"], {"files_created": 0, "verified": 0})
        self.assertEqual(p_po["partial_state"], "CLEAN")
        self.assertEqual(list(target_preopen.iterdir()), [])

    def test_init_empty_dir_succeeds_and_nonempty_rejected(self) -> None:
        # Prepare a sibling fake package root so empty_dir is NOT nested inside package_root
        pkg_src = self.work / "pkg-src"
        pkg_src.mkdir()
        shutil.copy2(REPO_ROOT / "SKILLS-INDEX.md", pkg_src / "SKILLS-INDEX.md")
        shutil.copytree(REPO_ROOT / "vault", pkg_src / "vault")
        shutil.copytree(REPO_ROOT / "skills", pkg_src / "skills")

        empty_dir = self.work / "fresh-target"
        empty_dir.mkdir()
        p_ok, c_ok = run_init(str(empty_dir), package_root=pkg_src)
        self.assertEqual(c_ok, 0, p_ok)
        self.assertEqual(p_ok["status"], PASS)
        self.assertEqual(p_ok["reason"], "INITIALIZED")
        self.assertGreater(p_ok["counts"]["files_created"], 10)
        self.assertEqual(p_ok["counts"]["files_created"], p_ok["counts"]["verified"])
        self.assertTrue((empty_dir / "vault" / "CLAUDE.md").is_file())
        self.assertTrue((empty_dir / "vault" / "COPY_TO_YOUR_AGENT.md").is_file())
        self.assertTrue((empty_dir / "SKILLS-INDEX.md").is_file())

        # Non-empty target must NOT be overwritten or receive new files
        nonempty = self.work / "nonempty"
        nonempty.mkdir()
        marker = nonempty / "keep.txt"
        marker.write_bytes(b"ORIGINAL_DATA")
        p_ne, c_ne = run_init(str(nonempty), package_root=pkg_src)
        self.assertEqual(c_ne, 1)
        self.assertEqual(p_ne["reason"], "TARGET_NOT_EMPTY")
        self.assertEqual([p.name for p in nonempty.iterdir()], ["keep.txt"])
        self.assertEqual(marker.read_bytes(), b"ORIGINAL_DATA")

        # Overlapping with package root rejected
        p_ov, c_ov = run_init(str(REPO_ROOT / "vault"))
        self.assertEqual(c_ov, 1)
        self.assertEqual(p_ov["reason"], "UNSAFE_TARGET_DIR")
        p_ov2, c_ov2 = run_init(str(empty_dir))
        self.assertEqual(c_ov2, 1)
        self.assertEqual(p_ov2["reason"], "UNSAFE_TARGET_DIR")

    def test_init_v2_layout_verifies_lint_skills_user_g1_and_rejects_classic(self) -> None:
        from datetime import date

        from g1 import gap_check
        from ops.lint import run_lint
        from ops.profile import run_read_user

        pkg_src = self.work / "pkg-v2-src"
        pkg_src.mkdir()
        shutil.copy2(REPO_ROOT / "SKILLS-INDEX.md", pkg_src / "SKILLS-INDEX.md")
        shutil.copytree(REPO_ROOT / "vault", pkg_src / "vault")
        shutil.copytree(REPO_ROOT / "skills", pkg_src / "skills")
        # Inject non-manifest extra file and hidden config dir that MUST NOT be copied.
        (pkg_src / "vault" / "personal" / "extra.md").write_text("private extra", encoding="utf-8")
        obs = pkg_src / "vault" / ".obsidian"
        obs.mkdir()
        (obs / "app.json").write_text('{"local": true}', encoding="utf-8")

        # classic MUST be rejected without writing anything
        classic_dir = self.work / "init-classic-target"
        classic_dir.mkdir()
        p_cls, c_cls = run_init(str(classic_dir), layout="classic", package_root=pkg_src)
        self.assertEqual(c_cls, 1)
        self.assertEqual(p_cls["reason"], "UNSUPPORTED_INIT_LAYOUT")
        self.assertEqual(p_cls["counts"], {"files_created": 0, "verified": 0})
        self.assertEqual(list(classic_dir.iterdir()), [])

        # v2 initializes cleanly with exact 27 files and all 5 V2 top-level roots
        target = self.work / "init-v2-target"
        target.mkdir()
        p_v2, c_v2 = run_init(str(target), layout="v2", package_root=pkg_src)
        self.assertEqual(c_v2, 0, p_v2)
        self.assertEqual(p_v2["status"], PASS)
        self.assertEqual(p_v2["layout"], "v2")
        self.assertEqual(p_v2["counts"], {"files_created": 27, "verified": 27})
        self.assertEqual(p_v2["partial_state"], "NONE")

        v_root = target / "vault"
        for root_name in (
            "01-Profile-个人档案",
            "02-Projects-项目",
            "03-Inbox-收件箱",
            "04-Archive-归档",
            "05-System-系统",
        ):
            self.assertTrue((v_root / root_name).is_dir(), root_name)
        self.assertFalse((v_root / "01-Profile-个人档案" / "extra.md").exists())
        self.assertFalse((v_root / ".obsidian").exists())
        self.assertTrue((v_root / "03-Inbox-收件箱" / "收集箱" / "README.md").is_file())
        self.assertTrue((v_root / "03-Inbox-收件箱" / "Pending-待确认" / "triage-demo.md").is_file())
        self.assertIn(
            "vault/01-Profile-个人档案/USER.md",
            (v_root / "05-System-系统" / "Templates-模板" / "personal-change.md").read_text(encoding="utf-8"),
        )

        # Cross-module checks on initialized V2 target
        sk_res, sk_code = run_check_skills(str(target))
        self.assertEqual(sk_code, 0, sk_res)
        self.assertEqual(sk_res["status"], PASS)
        self.assertEqual(sk_res["counts"]["verified"], 2)

        ru_res, ru_code = run_read_user(str(v_root), requested_layout="v2")
        self.assertEqual(ru_code, 0, ru_res)
        self.assertEqual(ru_res["status"], PASS)
        self.assertEqual(ru_res["l1_map"], sorted(["工作语言与输出偏好", "常用工作节奏", "长期关注主题", "非敏感个人背景", "AI使用习惯", "工作方式与协作偏好"]))

        lint_res, lint_code = run_lint(str(v_root), requested_layout="v2", gate=True, today_str="2026-12-26")
        self.assertEqual(lint_code, 0, lint_res)
        self.assertTrue(lint_res["gate_passed"], lint_res)
        self.assertEqual(lint_res["warn_count"], 0, lint_res)
        self.assertEqual(lint_res["fail_count"], 0, lint_res)
        self.assertEqual(lint_res["unknown_count"], 0, lint_res)

        g1_res = gap_check.inspect(v_root, None, today=date(2026, 12, 26), init=True, layout="v2")
        self.assertEqual(g1_res["status"], "BASELINE")
        self.assertEqual(g1_res["next_state"]["known"], ["community"])

    def test_unc_and_windows_path_forms_zero_io(self) -> None:
        unc_variants = (
            r"\\192.0.2.1\share\x",
            "//192.0.2.1/share/x",
            "/\\example.invalid/x",
            "\\/example.invalid/x",
        )
        for bad in unc_variants:
            with mock.patch("os.lstat", side_effect=AssertionError("lstat must not run for UNC")) as m_lstat:
                self.assertEqual(run_triage_preview(bad)[1], 1)
                self.assertEqual(run_conflicts(bad)[1], 1)
                self.assertEqual(run_conflicts(str(self.vault), ignore_file=bad)[1], 1)
                self.assertEqual(run_check_skills(bad)[1], 1)
                self.assertEqual(run_init(bad)[1], 1)
                self.assertEqual(m_lstat.call_count, 0)

        if os.name == "nt":
            for bad in (r"\vault", "/vault", "C:vault"):
                with mock.patch("os.lstat", side_effect=AssertionError("lstat must not run")) as m_lstat:
                    self.assertEqual(run_triage_preview(bad)[0]["reason"], "UNSUPPORTED_PATH_FORM")
                    self.assertEqual(run_conflicts(bad)[0]["reason"], "UNSUPPORTED_PATH_FORM")
                    self.assertEqual(run_check_skills(bad)[0]["reason"], "UNSUPPORTED_PATH_FORM")
                    self.assertEqual(run_init(bad)[0]["reason"], "UNSUPPORTED_PATH_FORM")
                    self.assertEqual(m_lstat.call_count, 0)

    def test_windows_real_junction_governance_rejected(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows junction test requires Windows")

        real_parent = self.work / "real-gov"
        sub_vault = real_parent / "sub-vault"
        shutil.copytree(self.vault, sub_vault)
        junc = self.work / "junc-gov"
        mk = subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(real_parent)], capture_output=True, text=True)
        if mk.returncode != 0:
            self.skipTest(f"mklink /J unavailable: {mk.returncode}")
        try:
            self.assertEqual(run_triage_preview(str(junc / "sub-vault"))[0]["reason"], "UNSAFE_LINK_DETECTED")
            self.assertEqual(run_conflicts(str(junc / "sub-vault"))[0]["reason"], "UNSAFE_LINK_DETECTED")
            self.assertEqual(run_check_skills(str(junc / "sub-vault"))[0]["reason"], "UNSAFE_LINK_DETECTED")
            empty_inside = real_parent / "empty"
            empty_inside.mkdir()
            self.assertEqual(run_init(str(junc / "empty"))[0]["reason"], "UNSAFE_LINK_DETECTED")
        finally:
            subprocess.run(["cmd", "/c", "rmdir", str(junc)], capture_output=True)
            self.assertFalse(junc.exists())


if __name__ == "__main__":
    unittest.main()
