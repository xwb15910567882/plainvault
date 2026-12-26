"""Comprehensive unit and integration tests for `ops/refactor.py` (V2-P2b, Contract 5)."""

from __future__ import annotations

import hashlib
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

from ops import FAIL, PASS, WARN  # noqa: E402
from ops import refactor as rf_mod  # noqa: E402
from ops.refactor import (  # noqa: E402
    compute_plan_sha256,
    map_legacy_rel_to_v2,
    rewrite_markdown_links_for_move,
    run_refactor_tree,
)


def _make_work_root() -> Path:
    base = Path(os.environ.get("OPS_TEST_WORKDIR", str(REPO_ROOT / ".ops-test-work")))
    base.mkdir(parents=True, exist_ok=True)
    case_dir = base / ("rf-" + uuid.uuid4().hex[:12])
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


def _sha_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().upper()


def _snapshot_tree(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[p.relative_to(root).as_posix()] = _sha_file(p)
    return out


def _locks_pass() -> tuple[dict[str, object], int]:
    return {
        "schema": 1,
        "status": PASS,
        "reason": "NO_WATCHED_PROCESS_COUNTED",
        "directory_lock_verified": False,
        "manual_confirmation_required": True,
        "counts": {"Obsidian.exe": 0, "syncthing.exe": 0, "codex.exe": 0},
    }, 0


def _locks_warn() -> tuple[dict[str, object], int]:
    return {
        "schema": 1,
        "status": WARN,
        "reason": "POTENTIAL_PROCESS_ACTIVE",
        "directory_lock_verified": False,
        "manual_confirmation_required": True,
        "counts": {"Obsidian.exe": 1, "syncthing.exe": 0, "codex.exe": 0},
    }, 0


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-B", "-m", "ops", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


class RefactorTreeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = _make_work_root()
        self.addCleanup(_cleanup_work_root, self.work)
        self.vault = self.work / "vault"
        self.wdir = self.work / "mig-work"
        self.bdir = self.work / "mig-backup"
        self.wdir.mkdir()
        self.bdir.mkdir()
        shutil.copytree(REPO_ROOT / "vault", self.vault)
        # Ensure hidden dir is preserved untouched and ignored.
        obs = self.vault / ".obsidian"
        obs.mkdir()
        (obs / "app.json").write_text('{"keep": true}\n', encoding="utf-8")

    def _add_frozen_and_spaced_projects(self) -> tuple[bytes, bytes]:
        frozen_dir = self.vault / "projects" / "old-frozen"
        frozen_dir.mkdir(parents=True)
        frozen_bytes = b"# Frozen\nSECRET_FROZEN_SENTINEL_12345\n"
        (frozen_dir / "README.md").write_bytes(frozen_bytes)

        spaced_dir = self.vault / "projects" / "my space"
        spaced_dir.mkdir(parents=True)
        spaced_body = b"# Spaced\n\nSee [community](../community/README.md) and [hist](docs/spec-V1.0.md).\n"
        (spaced_dir / "README.md").write_bytes(spaced_body)
        (spaced_dir / "CURRENT.md").write_text(
            "# Current\n\n- **现行依据**：[docs/spec-V1.0.md](docs/spec-V1.0.md)\n",
            encoding="utf-8",
        )
        (spaced_dir / "DECISIONS.md").write_text("# Decisions\n\n- [old](docs/spec-V1.0.md)\n", encoding="utf-8")
        docs_dir = spaced_dir / "docs"
        docs_dir.mkdir()
        hist_bytes = b"---\nversion: V1.0\n---\n# Old spec [idx](../../../AI-INDEX.md)\n"
        (docs_dir / "spec-V1.0.md").write_bytes(hist_bytes)

        idx = self.vault / "AI-INDEX.md"
        idx.write_text(
            idx.read_text(encoding="utf-8")
            + "\n| 空格演示 | 拆分项目 | [README](projects/my%20space/README.md) | [CURRENT](projects/my%20space/CURRENT.md) | 测试 |\n"
            + "\n## 冻结项目\n\n- [old-frozen](projects/old-frozen/README.md)\n",
            encoding="utf-8",
        )
        return frozen_bytes, hist_bytes

    def test_full_legacy_to_v2_lifecycle_verify_and_rollback(self) -> None:
        frozen_bytes, hist_bytes = self._add_frozen_and_spaced_projects()
        orig_snapshot = _snapshot_tree(self.vault)
        user_orig = (self.vault / "personal" / "USER.md").read_bytes()

        # 1) Unapproved dry-run MUST NOT read personal/ or frozen project bodies.
        real_read = rf_mod._read_regular_single_bytes
        read_rels: list[str] = []

        def _spy_read(path: Path, **kw: object):
            if path.is_relative_to(self.vault):
                read_rels.append(path.relative_to(self.vault).as_posix())
            return real_read(path, **kw)

        with mock.patch.object(rf_mod, "_read_regular_single_bytes", side_effect=_spy_read):
            dr_un, c_un = run_refactor_tree(str(self.vault), str(self.wdir), str(self.bdir), mode="dry-run")
        self.assertEqual(c_un, 0, dr_un)
        self.assertFalse(dr_un["apply_ready"])
        self.assertEqual(dr_un["counts"]["restricted_unapproved"], 2)
        self.assertFalse(any("USER.md" in r or "old-frozen" in r for r in read_rels), read_rels)
        self.assertEqual(_snapshot_tree(self.vault), orig_snapshot)

        # Apply with unapproved plan MUST fail closed.
        plan_un = self.wdir / dr_un["plan_filename"]
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            ap_un, c_ap_un = run_refactor_tree(
                str(self.vault),
                str(self.wdir),
                str(self.bdir),
                mode="apply",
                plan_path_str=str(plan_un),
                expected_plan_sha256=dr_un["plan_sha256"],
                confirm_single_writer=True,
                confirm_sync_idle=True,
                confirm_backup_verified=True,
            )
        self.assertEqual(c_ap_un, 1)
        self.assertEqual(ap_un["reason"], "PLAN_NOT_READY")

        # 2) Approved dry-run
        dr, c_dr = run_refactor_tree(
            str(self.vault),
            str(self.wdir),
            str(self.bdir),
            mode="dry-run",
            approve_restricted_move=True,
        )
        self.assertEqual(c_dr, 0, dr)
        self.assertTrue(dr["apply_ready"], dr)
        plan_path = self.wdir / dr["plan_filename"]
        plan_sha = dr["plan_sha256"]
        self.assertNotIn(str(self.vault), plan_path.read_text(encoding="utf-8"))
        self.assertNotIn("SECRET_FROZEN_SENTINEL_12345", plan_path.read_text(encoding="utf-8"))

        # 3) Missing confirmation / bad sha / active lock process all blocked
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            r_nc, c_nc = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_path), expected_plan_sha256=plan_sha,
                confirm_single_writer=True, confirm_sync_idle=False, confirm_backup_verified=True,
            )
            self.assertEqual(c_nc, 1)
            self.assertEqual(r_nc["reason"], "CONFIRMATIONS_REQUIRED")

            r_bad, c_bad = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_path), expected_plan_sha256="0" * 64,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
            self.assertEqual(c_bad, 1)
            self.assertEqual(r_bad["reason"], "PLAN_SHA256_MISMATCH")

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_warn()):
            r_lk, c_lk = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_path), expected_plan_sha256=plan_sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
            self.assertEqual(c_lk, 1)
            self.assertEqual(r_lk["reason"], "WATCHED_PROCESS_ACTIVE")
            self.assertFalse(r_lk["lock_precheck"]["directory_lock_verified"])

        self.assertEqual(_snapshot_tree(self.vault), orig_snapshot)

        # 4) Batch 1 apply
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            ap1, c_ap1 = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_path), expected_plan_sha256=plan_sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(c_ap1, 0, ap1)
        self.assertEqual(ap1["phase"], "APPLIED_RESIDUAL_OLD_ROOTS")
        self.assertFalse(ap1["migration_complete"])

        # Verbatim preservation checks
        self.assertEqual((self.vault / ".obsidian" / "app.json").read_text(encoding="utf-8"), '{"keep": true}\n')
        self.assertEqual((self.vault / "01-Profile-个人档案" / "USER.md").read_bytes(), user_orig)
        self.assertEqual((self.vault / "02-Projects-项目" / "old-frozen" / "README.md").read_bytes(), frozen_bytes)
        self.assertEqual((self.vault / "02-Projects-项目" / "my space" / "docs" / "spec-V1.0.md").read_bytes(), hist_bytes)
        self.assertIn(
            "02-Projects-项目/my%20space/README.md",
            (self.vault / "AI-INDEX.md").read_text(encoding="utf-8"),
        )

        # 5) Transition verify -> WARN (not complete yet)
        vf1, c_vf1 = run_refactor_tree(
            str(self.vault), str(self.wdir), str(self.bdir),
            mode="verify", plan_path_str=str(plan_path), expected_plan_sha256=plan_sha,
            today_str="2026-12-26",
        )
        self.assertEqual(c_vf1, 0, vf1)
        self.assertEqual(vf1["status"], WARN)
        self.assertEqual(vf1["reason"], "RESIDUAL_OLD_ROOTS_PENDING_CLEANUP")
        self.assertFalse(vf1["migration_complete"])

        # 6) Batch 2 rejects non-empty legacy root
        stray = self.vault / "inbox" / "stray.txt"
        stray.write_text("do not delete", encoding="utf-8")
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rt_bad, c_rt_bad = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_path), expected_plan_sha256=plan_sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                retire_empty_legacy_roots=True,
            )
        self.assertEqual(c_rt_bad, 1)
        self.assertEqual(rt_bad["reason"], "LEGACY_ROOT_NOT_EMPTY")
        self.assertTrue(stray.exists())
        stray.unlink()

        # Clean batch 2 retires empty legacy roots (completion is ONLY reported by verify)
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rt_ok, c_rt_ok = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_path), expected_plan_sha256=plan_sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                retire_empty_legacy_roots=True,
            )
        self.assertEqual(c_rt_ok, 0, rt_ok)
        self.assertEqual(rt_ok["phase"], "APPLIED_COMPLETE")
        self.assertFalse(rt_ok["migration_complete"])

        # 7) Final verify runs P3 ops lint and reports VERIFIED_COMPLETE
        vf2, c_vf2 = run_refactor_tree(
            str(self.vault), str(self.wdir), str(self.bdir),
            mode="verify", plan_path_str=str(plan_path), expected_plan_sha256=plan_sha,
            today_str="2026-12-26",
        )
        self.assertEqual(c_vf2, 0, vf2)
        self.assertEqual(vf2["status"], PASS)
        self.assertEqual(vf2["reason"], "VERIFIED_COMPLETE")
        self.assertTrue(vf2["migration_complete"])
        self.assertEqual(vf2["lint"]["status"], PASS)

        # 8) Full rollback restores exact original bytes
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rb, c_rb = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="rollback", plan_path_str=str(plan_path), expected_plan_sha256=plan_sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(c_rb, 0, rb)
        self.assertEqual(rb["reason"], "ROLLED_BACK")
        self.assertEqual(_snapshot_tree(self.vault), orig_snapshot)

    def test_classic_to_v2_migrate_verify_and_rollback(self) -> None:
        cv = self.work / "classic-vault"
        pdir = cv / "10-项目" / "demo"
        pdir.mkdir(parents=True)
        (cv / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
        (cv / "AI-POLICY.md").write_text("# Policy\n", encoding="utf-8")
        (cv / "AI-INDEX.md").write_text("[demo](10-项目/demo/README.md)\n", encoding="utf-8")
        (pdir / "README.md").write_text("[CURRENT](CURRENT.md)\n", encoding="utf-8")
        (pdir / "CURRENT.md").write_text("- **现行依据**：[spec-V1.0.md](spec-V1.0.md)\n", encoding="utf-8")
        (pdir / "DECISIONS.md").write_text("# Decisions\n", encoding="utf-8")
        (pdir / "spec-V1.0.md").write_text("---\nversion: V1.0\n---\nbody\n", encoding="utf-8")
        orig = _snapshot_tree(cv)

        dr, c_dr = run_refactor_tree(str(cv), str(self.wdir), str(self.bdir), mode="dry-run")
        self.assertEqual(c_dr, 0, dr)
        self.assertEqual(dr["source_layout"], "classic")
        self.assertTrue(dr["apply_ready"], dr)
        plan_path = self.wdir / dr["plan_filename"]

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            ap1, c1 = run_refactor_tree(
                str(cv), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_path), expected_plan_sha256=dr["plan_sha256"],
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
            self.assertEqual(c1, 0, ap1)
            ap2, c2 = run_refactor_tree(
                str(cv), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_path), expected_plan_sha256=dr["plan_sha256"],
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                retire_empty_legacy_roots=True,
            )
            self.assertEqual(c2, 0, ap2)

        vf, cvf = run_refactor_tree(
            str(cv), str(self.wdir), str(self.bdir),
            mode="verify", plan_path_str=str(plan_path), expected_plan_sha256=dr["plan_sha256"],
            today_str="2026-12-26",
        )
        # classic never guesses or invents USER.md, so post-migration V2 lint honestly warns USER_FILE_MISSING
        self.assertEqual(cvf, 0, vf)
        self.assertEqual(vf["status"], WARN)
        self.assertEqual(vf["reason"], "POST_MIGRATION_LINT_WARN")
        self.assertFalse(vf["migration_complete"])
        self.assertEqual(vf["lint"]["status"], WARN)
        self.assertFalse((cv / "10-项目").exists())
        self.assertFalse((cv / "01-Profile-个人档案" / "USER.md").exists())

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rb, crb = run_refactor_tree(
                str(cv), str(self.wdir), str(self.bdir),
                mode="rollback", plan_path_str=str(plan_path), expected_plan_sha256=dr["plan_sha256"],
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(crb, 0, rb)
        self.assertEqual(_snapshot_tree(cv), orig)

    def test_isolation_security_and_layout_rejections(self) -> None:
        # UNC zero lstat
        for bad in (r"\\192.0.2.1\share\x", "//192.0.2.1/share/x"):
            with mock.patch("os.lstat", side_effect=AssertionError("lstat must not run for UNC")) as m_ls:
                r, c = run_refactor_tree(bad, str(self.wdir), str(self.bdir))
                self.assertEqual(c, 1)
                self.assertEqual(r["reason"], "UNC_PATH_REJECTED")
                self.assertEqual(m_ls.call_count, 0)

        # Overlapping work/backup/vault
        inside_w = self.vault / "w"
        inside_w.mkdir()
        self.assertEqual(run_refactor_tree(str(self.vault), str(inside_w), str(self.bdir))[0]["reason"], "WORK_DIR_OVERLAPS_VAULT")
        self.assertEqual(run_refactor_tree(str(self.vault), str(self.wdir), str(inside_w))[0]["reason"], "BACKUP_DIR_OVERLAPS_VAULT")
        self.assertEqual(run_refactor_tree(str(self.vault), str(self.wdir), str(self.wdir))[0]["reason"], "WORK_AND_BACKUP_OVERLAP")
        inside_w.rmdir()

        # Plan outside work-dir rejected
        out_plan = self.bdir / "outside-plan.json"
        self.assertEqual(
            run_refactor_tree(str(self.vault), str(self.wdir), str(self.bdir), plan_path_str=str(out_plan))[0]["reason"],
            "PLAN_PATH_OUTSIDE_WORK_DIR",
        )

        # CWD inside vault rejected
        old_cwd = os.getcwd()
        try:
            os.chdir(self.vault)
            self.assertEqual(run_refactor_tree(str(self.vault), str(self.wdir), str(self.bdir))[0]["reason"], "TOOL_OR_CWD_INSIDE_VAULT")
        finally:
            os.chdir(old_cwd)

        # Mixed dual roots rejected
        (self.vault / "02-Projects-项目").mkdir()
        self.assertEqual(run_refactor_tree(str(self.vault), str(self.wdir), str(self.bdir))[0]["reason"], "MIXED_LAYOUT_ROOTS")
        (self.vault / "02-Projects-项目").rmdir()

        # Hardlink detected in dry-run (apply_ready=False)
        hl_target = self.vault / "inbox" / "hl-orig.md"
        hl_link = self.vault / "inbox" / "hl-copy.md"
        hl_target.write_text("hl", encoding="utf-8")
        try:
            os.link(hl_target, hl_link)
            dr_hl, c_hl = run_refactor_tree(str(self.vault), str(self.wdir), str(self.bdir), approve_restricted_move=True)
            self.assertEqual(c_hl, 0)
            self.assertFalse(dr_hl["apply_ready"])
            self.assertTrue(any(cf["code"] == "HARDLINK_DETECTED" for cf in dr_hl["conflicts"]))
        finally:
            if hl_link.exists():
                hl_link.unlink()
            hl_target.unlink()

        # Real Windows junction inside vault rejected
        if os.name == "nt":
            ext_dir = self.work / "ext-junc-target"
            ext_dir.mkdir()
            junc = self.vault / "projects" / "bad-junc"
            mk = subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(ext_dir)], capture_output=True, text=True)
            if mk.returncode == 0:
                try:
                    dr_j, c_j = run_refactor_tree(str(self.vault), str(self.wdir), str(self.bdir), approve_restricted_move=True)
                    self.assertEqual(c_j, 0)
                    self.assertFalse(dr_j["apply_ready"])
                    self.assertTrue(any(cf["code"] == "UNSAFE_LINK_DETECTED" for cf in dr_j["conflicts"]))
                finally:
                    subprocess.run(["cmd", "/c", "rmdir", str(junc)], capture_output=True)

    def test_collisions_long_path_drift_interruption_and_conflict_freeze(self) -> None:
        # 1) Long path conflict
        dr_lp, _ = run_refactor_tree(
            str(self.vault), str(self.wdir), str(self.bdir),
            approve_restricted_move=True, max_path_len=20,
        )
        self.assertFalse(dr_lp["apply_ready"])
        self.assertTrue(any(cf["code"] == "PATH_TOO_LONG" for cf in dr_lp["conflicts"]))

        # 2) Case collision & destination already exists detection
        dr_cc, _ = run_refactor_tree(
            str(self.vault), str(self.wdir), str(self.bdir),
            approve_restricted_move=True,
        )
        self.assertTrue(dr_cc["apply_ready"])
        with mock.patch.object(
            rf_mod,
            "map_legacy_rel_to_v2",
            side_effect=lambda rel, lay: "03-Inbox-收件箱/Pending-待确认/dup.md" if rel.startswith("inbox/") else map_legacy_rel_to_v2(rel, lay),
        ):
            dr_dup, _ = run_refactor_tree(str(self.vault), str(self.wdir), str(self.bdir), approve_restricted_move=True)
            self.assertFalse(dr_dup["apply_ready"])
            self.assertTrue(any(cf["code"] == "DESTINATION_CASE_COLLISION" for cf in dr_dup["conflicts"]))

        # 3) Plan drift blocks apply with zero mutation
        plan_p = self.wdir / dr_cc["plan_filename"]
        (self.vault / "inbox" / "late-note.md").write_text("drift", encoding="utf-8")
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            r_drf, c_drf = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_p), expected_plan_sha256=dr_cc["plan_sha256"],
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(c_drf, 1)
        self.assertEqual(r_drf["reason"], "PLAN_DRIFT_DETECTED")
        (self.vault / "inbox" / "late-note.md").unlink()

        # 4) Simulated mid-move crash -> reject repeat apply -> verify detects -> rollback restores
        orig = _snapshot_tree(self.vault)
        hits = {"n": 0}

        def _crash_after_two(stage: str, _rel: str) -> None:
            if stage == "move":
                hits["n"] += 1
                if hits["n"] == 2:
                    raise RuntimeError("simulated power loss")

        rf_mod._after_action_hook = _crash_after_two
        try:
            with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
                with self.assertRaisesRegex(RuntimeError, "simulated power loss"):
                    run_refactor_tree(
                        str(self.vault), str(self.wdir), str(self.bdir),
                        mode="apply", plan_path_str=str(plan_p), expected_plan_sha256=dr_cc["plan_sha256"],
                        confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                    )
        finally:
            rf_mod._after_action_hook = None

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            r_rep, c_rep = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_p), expected_plan_sha256=dr_cc["plan_sha256"],
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(c_rep, 1)
        self.assertEqual(r_rep["reason"], "JOURNAL_ALREADY_EXISTS_INSPECT_OR_ROLLBACK")

        r_vi, c_vi = run_refactor_tree(
            str(self.vault), str(self.wdir), str(self.bdir),
            mode="verify", plan_path_str=str(plan_p), expected_plan_sha256=dr_cc["plan_sha256"],
        )
        self.assertEqual(c_vi, 1)
        self.assertEqual(r_vi["reason"], "INTERRUPTED_OR_UNKNOWN_STATE")

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            r_rbi, c_rbi = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="rollback", plan_path_str=str(plan_p), expected_plan_sha256=dr_cc["plan_sha256"],
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(c_rbi, 0, r_rbi)
        self.assertEqual(_snapshot_tree(self.vault), orig)

        # 5) Fresh migration + third-party edit & old-path occupation -> rollback freezes WHOLE batch (zero mutation)
        wdir2 = self.work / "w2"
        bdir2 = self.work / "b2"
        wdir2.mkdir()
        bdir2.mkdir()
        dr2, _ = run_refactor_tree(str(self.vault), str(wdir2), str(bdir2), approve_restricted_move=True)
        plan2 = wdir2 / dr2["plan_filename"]
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            self.assertEqual(
                run_refactor_tree(
                    str(self.vault), str(wdir2), str(bdir2),
                    mode="apply", plan_path_str=str(plan2), expected_plan_sha256=dr2["plan_sha256"],
                    confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                )[1],
                0,
            )
        new_rp = self.vault / "02-Projects-项目" / "reading-plan.md"
        old_rp = self.vault / "projects" / "reading-plan.md"
        new_rp.write_text("THIRD_PARTY_EDIT\n", encoding="utf-8")
        old_rp.write_text("OCCUPIED_BY_OTHER\n", encoding="utf-8")
        before_rb_snap = _snapshot_tree(self.vault)

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            r_cf, c_cf = run_refactor_tree(
                str(self.vault), str(wdir2), str(bdir2),
                mode="rollback", plan_path_str=str(plan2), expected_plan_sha256=dr2["plan_sha256"],
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(c_cf, 1)
        self.assertEqual(r_cf["reason"], "ROLLBACK_CONFLICTS_FROZEN")
        self.assertEqual(r_cf["reverted_moves"], 0)
        self.assertEqual(r_cf["reverted_rewrites"], 0)
        self.assertEqual(_snapshot_tree(self.vault), before_rb_snap)

    def test_cli_init_v2_and_refactor_tree_mutex(self) -> None:
        # Run CLI init from an isolated sibling package copy so target is strictly outside package root.
        pkg_cli = self.work / "pkg-cli"
        pkg_cli.mkdir()
        shutil.copy2(REPO_ROOT / "SKILLS-INDEX.md", pkg_cli / "SKILLS-INDEX.md")
        shutil.copytree(REPO_ROOT / "ops", pkg_cli / "ops", ignore=shutil.ignore_patterns("tests", "__pycache__"))
        shutil.copytree(REPO_ROOT / "offline", pkg_cli / "offline", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(REPO_ROOT / "vault", pkg_cli / "vault")
        shutil.copytree(REPO_ROOT / "skills", pkg_cli / "skills")
        init_dir = self.work / "cli-init-v2"
        init_dir.mkdir()
        cp_i = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", "-m", "ops", "init", "--target", str(init_dir), "--layout", "v2"],
            cwd=str(pkg_cli),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(cp_i.returncode, 0, cp_i.stderr or cp_i.stdout)
        pi = json.loads(cp_i.stdout)
        self.assertEqual(pi["layout"], "v2")
        self.assertEqual(pi["counts"], {"files_created": 27, "verified": 27})

        # Invalid --layout classic rejected at CLI argument boundary with exit code 2
        cp_cls = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", "-m", "ops", "init", "--target", str(init_dir), "--layout", "classic"],
            cwd=str(pkg_cli),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(cp_cls.returncode, 2)

        # Mutually exclusive mode flags rejected with exit code 2
        cp_mx = _run_cli(
            "refactor-tree", "--root", str(self.vault), "--work-dir", str(self.wdir), "--target-backup", str(self.bdir),
            "--dry-run", "--apply",
        )
        self.assertEqual(cp_mx.returncode, 2)

        # --retire-empty-legacy-roots without --apply rejected with exit code 2
        cp_rt = _run_cli(
            "refactor-tree", "--root", str(self.vault), "--work-dir", str(self.wdir), "--target-backup", str(self.bdir),
            "--verify", "--retire-empty-legacy-roots",
        )
        self.assertEqual(cp_rt.returncode, 2)

        # Default dry-run via CLI succeeds
        cp_dr = _run_cli(
            "refactor-tree", "--root", str(self.vault), "--work-dir", str(self.wdir), "--target-backup", str(self.bdir),
            "--approve-restricted-move",
        )
        self.assertEqual(cp_dr.returncode, 0, cp_dr.stderr or cp_dr.stdout)
        p_dr = json.loads(cp_dr.stdout)
        self.assertEqual(p_dr["mode"], "dry-run")
        self.assertTrue(p_dr["apply_ready"])

    def test_link_rewriter_preserves_fences_code_and_external_links(self) -> None:
        src = (
            "[ext](https://example.com/a)\n"
            "[up](../docs/workflow.md)\n"
            "`[inline-code](projects/a.md)`\n"
            "```\n[fenced](projects/a.md)\n```\n"
            "[spaced](projects/my%20doc.md#sec \"Title\")\n"
        )
        out, count = rewrite_markdown_links_for_move(
            src,
            "AI-INDEX.md",
            "AI-INDEX.md",
            {"projects/my doc.md": "02-Projects-项目/my doc.md", "projects/a.md": "02-Projects-项目/a.md"},
        )
        self.assertEqual(count, 1)
        self.assertIn("[ext](https://example.com/a)", out)
        self.assertIn("[up](../docs/workflow.md)", out)
        self.assertIn("`[inline-code](projects/a.md)`", out)
        self.assertIn("```\n[fenced](projects/a.md)\n```", out)
        self.assertIn('[spaced](02-Projects-项目/my%20doc.md#sec "Title")', out)
        # Ensure compute_plan_sha256 ignores plan_sha256 field
        sample = {"a": 1, "b": "x"}
        s1 = compute_plan_sha256(sample)
        s2 = compute_plan_sha256({**sample, "plan_sha256": "F" * 64})
        self.assertEqual(s1, s2)

    def _run_batch1(self, vault: Path, wdir: Path, bdir: Path) -> tuple[dict[str, object], Path]:
        dr, c_dr = run_refactor_tree(str(vault), str(wdir), str(bdir), approve_restricted_move=True)
        self.assertEqual(c_dr, 0, dr)
        self.assertTrue(dr["apply_ready"], dr)
        plan_p = wdir / str(dr["plan_filename"])
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            ap1, c_ap1 = run_refactor_tree(
                str(vault), str(wdir), str(bdir),
                mode="apply", plan_path_str=str(plan_p), expected_plan_sha256=str(dr["plan_sha256"]),
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(c_ap1, 0, ap1)
        self.assertFalse(ap1["migration_complete"])
        return dr, plan_p

    def test_review_31_all_backups_verified_and_completion_only_on_verify(self) -> None:
        dr, plan_p = self._run_batch1(self.vault, self.wdir, self.bdir)
        sha = str(dr["plan_sha256"])
        batch_bdir = self.bdir / str(dr["batch_id"])
        user_bak = batch_bdir / "personal" / "USER.md"
        orig_bak = user_bak.read_bytes()

        # Corrupt pure-move backup -> batch 2 and verify MUST fail without retiring anything
        user_bak.write_bytes(b"CORRUPTED_BACKUP")
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rt_cor, c_cor = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                retire_empty_legacy_roots=True,
            )
        self.assertEqual(c_cor, 1)
        self.assertEqual(rt_cor["reason"], "BACKUP_HASH_MISMATCH")
        self.assertFalse(rt_cor["migration_complete"])
        self.assertTrue((self.vault / "personal").is_dir())

        vf_cor, cvf_cor = run_refactor_tree(
            str(self.vault), str(self.wdir), str(self.bdir),
            mode="verify", plan_path_str=str(plan_p), expected_plan_sha256=sha,
            today_str="2026-12-26",
        )
        self.assertEqual(cvf_cor, 1)
        self.assertEqual(vf_cor["reason"], "BACKUP_HASH_MISMATCH")
        self.assertFalse(vf_cor["migration_complete"])

        # Missing pure-move backup -> BACKUP_MISSING
        user_bak.unlink()
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rt_mis, c_mis = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                retire_empty_legacy_roots=True,
            )
        self.assertEqual(c_mis, 1)
        self.assertEqual(rt_mis["reason"], "BACKUP_MISSING")
        self.assertTrue((self.vault / "personal").is_dir())

        # Restore backup -> batch 2 succeeds with migration_complete=False; verify flips to True
        user_bak.write_bytes(orig_bak)
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rt_ok, c_ok = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                retire_empty_legacy_roots=True,
            )
        self.assertEqual(c_ok, 0, rt_ok)
        self.assertFalse(rt_ok["migration_complete"])
        vf_ok, cvf_ok = run_refactor_tree(
            str(self.vault), str(self.wdir), str(self.bdir),
            mode="verify", plan_path_str=str(plan_p), expected_plan_sha256=sha,
            today_str="2026-12-26",
        )
        self.assertEqual(cvf_ok, 0, vf_ok)
        self.assertTrue(vf_ok["migration_complete"])

    def test_review_32_rollback_preflight_freezes_entire_batch_zero_mutation(self) -> None:
        dr, plan_p = self._run_batch1(self.vault, self.wdir, self.bdir)
        sha = str(dr["plan_sha256"])

        # Case A: third-party placeholder at old projects/community/README.md -> ZERO vault changes
        placeholder = self.vault / "projects" / "community" / "README.md"
        placeholder.write_text("THIRD_PARTY_PLACEHOLDER\n", encoding="utf-8")
        snap_a = _snapshot_tree(self.vault)
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rb_a, c_a = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="rollback", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(c_a, 1)
        self.assertEqual(rb_a["reason"], "ROLLBACK_CONFLICTS_FROZEN")
        self.assertEqual(rb_a["reverted_moves"], 0)
        self.assertEqual(rb_a["reverted_rewrites"], 0)
        self.assertEqual(_snapshot_tree(self.vault), snap_a)
        placeholder.unlink()

        # Case B: third-party edit to AI-INDEX.md -> ZERO vault changes (no project moved back)
        idx = self.vault / "AI-INDEX.md"
        idx_orig = idx.read_bytes()
        idx.write_bytes(idx_orig + b"\n<!-- third party -->\n")
        snap_b = _snapshot_tree(self.vault)
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rb_b, c_b = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="rollback", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(c_b, 1)
        self.assertEqual(rb_b["reason"], "ROLLBACK_CONFLICTS_FROZEN")
        self.assertEqual(_snapshot_tree(self.vault), snap_b)

    def test_review_33_retire_bound_to_plan_and_protects_late_and_hidden_dirs(self) -> None:
        # Pre-existing empty dir MUST be retired cleanly and restored on rollback.
        empty_orig = self.vault / "projects" / "empty-original"
        empty_orig.mkdir()
        dr, plan_p = self._run_batch1(self.vault, self.wdir, self.bdir)
        sha = str(dr["plan_sha256"])
        self.assertIn("projects/empty-original", dr["retirable_dirs"])

        # Late-added empty dir and hidden empty dir MUST block retirement and survive untouched.
        late = self.vault / "projects" / "late-empty"
        hidden = self.vault / "projects" / ".cache"
        late.mkdir()
        hidden.mkdir()
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rt_blk, c_blk = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                retire_empty_legacy_roots=True,
            )
        self.assertEqual(c_blk, 1)
        self.assertEqual(rt_blk["reason"], "LEGACY_ROOT_NOT_EMPTY")
        self.assertTrue(late.is_dir())
        self.assertTrue(hidden.is_dir())
        self.assertTrue(empty_orig.is_dir())
        late.rmdir()
        hidden.rmdir()

        # Now retire succeeds and rollback recreates projects/empty-original
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rt_ok, c_ok = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                retire_empty_legacy_roots=True,
            )
        self.assertEqual(c_ok, 0, rt_ok)
        self.assertFalse(empty_orig.exists())
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rb, c_rb = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="rollback", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(c_rb, 0, rb)
        self.assertTrue(empty_orig.is_dir())

        # Hidden dir present BEFORE dry-run MUST mark legacy_roots_blocked and block batch 2
        wdir2, bdir2 = self.work / "w33b", self.work / "b33b"
        wdir2.mkdir()
        bdir2.mkdir()
        pre_hidden = self.vault / "projects" / ".hidden-keep"
        pre_hidden.mkdir()
        dr2, plan2 = self._run_batch1(self.vault, wdir2, bdir2)
        self.assertTrue(dr2["legacy_roots_blocked"])
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rt_hb, c_hb = run_refactor_tree(
                str(self.vault), str(wdir2), str(bdir2),
                mode="apply", plan_path_str=str(plan2), expected_plan_sha256=str(dr2["plan_sha256"]),
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                retire_empty_legacy_roots=True,
            )
        self.assertEqual(c_hb, 1)
        self.assertEqual(rt_hb["reason"], "LEGACY_ROOT_NOT_EMPTY")
        self.assertTrue(pre_hidden.is_dir())

    def test_review_34_journal_write_failure_never_reports_success_and_recovers_dirs(self) -> None:
        empty_orig = self.vault / "projects" / "empty-original"
        empty_orig.mkdir()
        orig_snap = _snapshot_tree(self.vault)
        dr, plan_p = self._run_batch1(self.vault, self.wdir, self.bdir)
        sha = str(dr["plan_sha256"])
        real_save = rf_mod._save_journal

        # Fail final APPLIED_COMPLETE save in batch 2
        def _fail_retire_complete(jp: Path, jdata: dict[str, object]):
            if jdata.get("phase") == "APPLIED_COMPLETE":
                return False, "DISK_FULL_SIM"
            return real_save(jp, jdata)

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            with mock.patch.object(rf_mod, "_save_journal", side_effect=_fail_retire_complete):
                rt_f, c_rtf = run_refactor_tree(
                    str(self.vault), str(self.wdir), str(self.bdir),
                    mode="apply", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                    confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                    retire_empty_legacy_roots=True,
                )
        self.assertEqual(c_rtf, 1)
        self.assertEqual(rt_f["reason"], "RETIRE_JOURNAL_UNVERIFIED")
        self.assertFalse(empty_orig.exists())

        vf_int, c_vfi = run_refactor_tree(
            str(self.vault), str(self.wdir), str(self.bdir),
            mode="verify", plan_path_str=str(plan_p), expected_plan_sha256=sha,
        )
        self.assertEqual(c_vfi, 1)
        self.assertEqual(vf_int["reason"], "INTERRUPTED_OR_UNKNOWN_STATE")

        # Fail ROLLBACK_IN_PROGRESS start save -> ZERO vault mutation
        snap_before_rb = _snapshot_tree(self.vault)
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            with mock.patch.object(rf_mod, "_save_journal", return_value=(False, "DISK_FULL_START")):
                rb_s, c_rbs = run_refactor_tree(
                    str(self.vault), str(self.wdir), str(self.bdir),
                    mode="rollback", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                    confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                )
        self.assertEqual(c_rbs, 1)
        self.assertEqual(rb_s["reason"], "ROLLBACK_JOURNAL_WRITE_FAILED")
        self.assertEqual(_snapshot_tree(self.vault), snap_before_rb)

        # Fail final ROLLED_BACK save -> MUST report ROLLBACK_JOURNAL_UNVERIFIED (never PASS)
        def _fail_rb_final(jp: Path, jdata: dict[str, object]):
            if jdata.get("phase") == "ROLLED_BACK":
                return False, "DISK_FULL_FINAL"
            return real_save(jp, jdata)

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            with mock.patch.object(rf_mod, "_save_journal", side_effect=_fail_rb_final):
                rb_f, c_rbf = run_refactor_tree(
                    str(self.vault), str(self.wdir), str(self.bdir),
                    mode="rollback", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                    confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                )
        self.assertEqual(c_rbf, 1)
        self.assertEqual(rb_f["reason"], "ROLLBACK_JOURNAL_UNVERIFIED")
        self.assertTrue(empty_orig.is_dir())
        self.assertEqual(_snapshot_tree(self.vault), orig_snap)

    def test_review_35_dir_links_resolvability_and_template_parity_with_init_v2(self) -> None:
        from ops.governance import run_init

        probe = self.vault / "templates" / "probe.md"
        probe.write_text("# Probe\n\n- [dir](../projects/)\n", encoding="utf-8")

        # Broken rewritten link MUST trigger UNRESOLVED_REWRITTEN_LINK in dry-run
        real_rw = rf_mod.rewrite_markdown_links_for_move

        def _bad_rw(text: str, old_rel: str, new_rel: str, mm: dict[str, str], **kw):
            if old_rel == "templates/probe.md":
                return text.replace("../projects/", "../../nonexistent/target/"), 1
            return real_rw(text, old_rel, new_rel, mm, **kw)

        with mock.patch.object(rf_mod, "rewrite_markdown_links_for_move", side_effect=_bad_rw):
            dr_bad, c_bad = run_refactor_tree(str(self.vault), str(self.wdir), str(self.bdir), approve_restricted_move=True)
        self.assertEqual(c_bad, 0)
        self.assertFalse(dr_bad["apply_ready"])
        self.assertTrue(any(cf["code"] == "UNRESOLVED_REWRITTEN_LINK" for cf in dr_bad["conflicts"]), dr_bad["conflicts"])

        # Normal migration rewrites [dir](../projects/) -> [dir](../../02-Projects-项目/) and updates personal-change.md
        wdir_ok, bdir_ok = self.work / "w35", self.work / "b35"
        wdir_ok.mkdir()
        bdir_ok.mkdir()
        dr, plan_p = self._run_batch1(self.vault, wdir_ok, bdir_ok)
        sha = str(dr["plan_sha256"])
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rt_ok, c_ok = run_refactor_tree(
                str(self.vault), str(wdir_ok), str(bdir_ok),
                mode="apply", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                retire_empty_legacy_roots=True,
            )
        self.assertEqual(c_ok, 0, rt_ok)
        migrated_probe = (self.vault / "05-System-系统" / "Templates-模板" / "probe.md").read_text(encoding="utf-8")
        self.assertIn("[dir](../../02-Projects-项目/)", migrated_probe)
        self.assertTrue((self.vault / "02-Projects-项目").is_dir())

        # Compare migrated personal-change.md byte-for-byte with init --layout v2
        pkg_src = self.work / "pkg35"
        pkg_src.mkdir()
        shutil.copy2(REPO_ROOT / "SKILLS-INDEX.md", pkg_src / "SKILLS-INDEX.md")
        shutil.copytree(REPO_ROOT / "vault", pkg_src / "vault")
        shutil.copytree(REPO_ROOT / "skills", pkg_src / "skills")
        init_out = self.work / "init35"
        init_out.mkdir()
        self.assertEqual(run_init(str(init_out), layout="v2", package_root=pkg_src)[1], 0)
        mig_pc = (self.vault / "05-System-系统" / "Templates-模板" / "personal-change.md").read_bytes()
        init_pc = (init_out / "vault" / "05-System-系统" / "Templates-模板" / "personal-change.md").read_bytes()
        self.assertNotIn(b"vault/personal/USER.md", mig_pc)
        self.assertEqual(mig_pc, init_pc)

    def test_review_36_lock_unknown_and_rollback_confirmations_enforced(self) -> None:
        dr, c_dr = run_refactor_tree(str(self.vault), str(self.wdir), str(self.bdir), approve_restricted_move=True)
        self.assertEqual(c_dr, 0)
        plan_p = self.wdir / str(dr["plan_filename"])
        sha = str(dr["plan_sha256"])
        orig_snap = _snapshot_tree(self.vault)

        locks_unk = ({
            "schema": 1,
            "status": "UNKNOWN",
            "reason": "UNSUPPORTED_PLATFORM",
            "directory_lock_verified": False,
            "manual_confirmation_required": True,
            "counts": None,
        }, 1)

        # UNKNOWN blocks batch 1 apply
        with mock.patch.object(rf_mod, "run_check_locks", return_value=locks_unk):
            ap_u, c_apu = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(c_apu, 1)
        self.assertEqual(ap_u["reason"], "LOCK_STATUS_UNKNOWN_MANUAL_REVIEW")
        self.assertEqual(_snapshot_tree(self.vault), orig_snap)

        # Run batch 1 cleanly, then test batch 2 UNKNOWN and rollback no-confirm/WARN/UNKNOWN
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            self.assertEqual(
                run_refactor_tree(
                    str(self.vault), str(self.wdir), str(self.bdir),
                    mode="apply", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                    confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                )[1],
                0,
            )
        post_b1_snap = _snapshot_tree(self.vault)

        with mock.patch.object(rf_mod, "run_check_locks", return_value=locks_unk):
            rt_u, c_rtu = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                retire_empty_legacy_roots=True,
            )
        self.assertEqual(c_rtu, 1)
        self.assertEqual(rt_u["reason"], "LOCK_STATUS_UNKNOWN_MANUAL_REVIEW")

        with mock.patch.object(rf_mod, "run_check_locks", side_effect=AssertionError("lock check must not run without confirms")):
            rb_nc, c_rbnc = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="rollback", plan_path_str=str(plan_p), expected_plan_sha256=sha,
            )
        self.assertEqual(c_rbnc, 1)
        self.assertEqual(rb_nc["reason"], "CONFIRMATIONS_REQUIRED")
        self.assertEqual(_snapshot_tree(self.vault), post_b1_snap)

        for bad_lock, exp_reason in ((_locks_warn(), "WATCHED_PROCESS_ACTIVE"), (locks_unk, "LOCK_STATUS_UNKNOWN_MANUAL_REVIEW")):
            with mock.patch.object(rf_mod, "run_check_locks", return_value=bad_lock):
                rb_l, c_rbl = run_refactor_tree(
                    str(self.vault), str(self.wdir), str(self.bdir),
                    mode="rollback", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                    confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                )
            self.assertEqual(c_rbl, 1)
            self.assertEqual(rb_l["reason"], exp_reason)
            self.assertEqual(_snapshot_tree(self.vault), post_b1_snap)

    def test_review_37_parent_swapped_to_junction_between_calls_rejected(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows junction test requires Windows")
        dr, plan_p = self._run_batch1(self.vault, self.wdir, self.bdir)
        sha = str(dr["plan_sha256"])

        # Replace empty legacy root `projects` with a junction to an outside sentinel dir.
        sentinel_dir = self.work / "sentinel-outside"
        sentinel_dir.mkdir()
        sentinel_file = sentinel_dir / "keep.txt"
        sentinel_file.write_bytes(b"SENTINEL_UNTOUCHED")
        before_mtime = sentinel_file.stat().st_mtime_ns
        proj_root = self.vault / "projects"
        shutil.rmtree(proj_root)
        mk = subprocess.run(["cmd", "/c", "mklink", "/J", str(proj_root), str(sentinel_dir)], capture_output=True, text=True)
        if mk.returncode != 0:
            sentinel_dir.mkdir(exist_ok=True)
            self.skipTest(f"mklink /J unavailable: {mk.returncode}")
        try:
            with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
                rt_j, c_rtj = run_refactor_tree(
                    str(self.vault), str(self.wdir), str(self.bdir),
                    mode="apply", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                    confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                    retire_empty_legacy_roots=True,
                )
                rb_j, c_rbj = run_refactor_tree(
                    str(self.vault), str(self.wdir), str(self.bdir),
                    mode="rollback", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                    confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                )
            self.assertEqual(c_rbj, 1)
            self.assertEqual(rb_j["reason"], "ROLLBACK_CONFLICTS_FROZEN")
            self.assertEqual(c_rtj, 1)
            self.assertEqual(rt_j["reason"], "UNSAFE_LINK_DETECTED")
            self.assertEqual(sentinel_file.read_bytes(), b"SENTINEL_UNTOUCHED")
            self.assertEqual(sentinel_file.stat().st_mtime_ns, before_mtime)
        finally:
            subprocess.run(["cmd", "/c", "rmdir", str(proj_root)], capture_output=True)

    def test_review2_32_same_bytes_reoccupation_freezes_without_deleting_new(self) -> None:
        dr, plan_p = self._run_batch1(self.vault, self.wdir, self.bdir)
        sha = str(dr["plan_sha256"])
        batch_bdir = self.bdir / str(dr["batch_id"])
        bak_bytes = (batch_bdir / "projects" / "community" / "README.md").read_bytes()

        # Reoccupy vacated old path with IDENTICAL original bytes while new copy stays.
        old_readme = self.vault / "projects" / "community" / "README.md"
        old_readme.write_bytes(bak_bytes)
        before_snap = _snapshot_tree(self.vault)
        new_readme = self.vault / "02-Projects-项目" / "community" / "README.md"
        self.assertTrue(new_readme.is_file())

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rb, c_rb = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="rollback", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(c_rb, 1)
        self.assertEqual(rb["reason"], "ROLLBACK_CONFLICTS_FROZEN")
        self.assertEqual(rb["reverted_moves"], 0)
        self.assertEqual(rb["reverted_rewrites"], 0)
        self.assertTrue(any(c.get("reason") == "OLD_PATH_REOCCUPIED_CONFLICT" for c in rb["frozen_conflicts"]), rb["frozen_conflicts"])
        self.assertTrue(new_readme.is_file())
        self.assertEqual(_snapshot_tree(self.vault), before_snap)
        self.assertEqual((batch_bdir / "projects" / "community" / "README.md").read_bytes(), bak_bytes)

        # Genuine INTENT_MOVE interruption with same bytes on both sides MUST still roll back cleanly.
        w2, b2 = self.work / "w32r2", self.work / "b32r2"
        w2.mkdir()
        b2.mkdir()
        v2 = self.work / "v32r2"
        shutil.copytree(REPO_ROOT / "vault", v2)
        orig_v2 = _snapshot_tree(v2)
        dr2, c_dr2 = run_refactor_tree(str(v2), str(w2), str(b2), approve_restricted_move=True)
        self.assertEqual(c_dr2, 0)
        p2 = w2 / str(dr2["plan_filename"])
        sha2 = str(dr2["plan_sha256"])

        real_unlink = Path.unlink

        def _crash_on_old_unlink(self_path: Path, *args, **kwargs):
            if self_path.as_posix().endswith("projects/community/README.md"):
                raise RuntimeError("simulated mid-move crash before unlink")
            return real_unlink(self_path, *args, **kwargs)

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            with mock.patch.object(Path, "unlink", _crash_on_old_unlink):
                with self.assertRaisesRegex(RuntimeError, "simulated mid-move crash"):
                    run_refactor_tree(
                        str(v2), str(w2), str(b2),
                        mode="apply", plan_path_str=str(p2), expected_plan_sha256=sha2,
                        confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                    )
            rb2, c_rb2 = run_refactor_tree(
                str(v2), str(w2), str(b2),
                mode="rollback", plan_path_str=str(p2), expected_plan_sha256=sha2,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(c_rb2, 0, rb2)
        self.assertEqual(rb2["reason"], "ROLLED_BACK")
        self.assertEqual(_snapshot_tree(v2), orig_v2)

    def test_review2_34_conflict_journal_save_failure_reports_persisted_phase_and_error(self) -> None:
        dr, plan_p = self._run_batch1(self.vault, self.wdir, self.bdir)
        sha = str(dr["plan_sha256"])
        journal_p = self.wdir / f"journal-{dr['batch_id']}.json"

        # Occupy old README with different bytes to trigger conflict preflight.
        (self.vault / "projects" / "community" / "README.md").write_text("DIFF_BYTES\n", encoding="utf-8")
        before_snap = _snapshot_tree(self.vault)

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            with mock.patch.object(rf_mod, "_save_journal", return_value=(False, "TEST_IO_ERROR")):
                rb, c_rb = run_refactor_tree(
                    str(self.vault), str(self.wdir), str(self.bdir),
                    mode="rollback", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                    confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                )
        self.assertEqual(c_rb, 1)
        self.assertEqual(rb["reason"], "ROLLBACK_CONFLICTS_FROZEN")
        self.assertFalse(rb["journal_saved"])
        self.assertEqual(rb["journal_error"], "TEST_IO_ERROR")
        self.assertEqual(rb["attempted_phase"], "ROLLBACK_BLOCKED_CONFLICTS")
        self.assertEqual(rb["phase"], "APPLIED_RESIDUAL_OLD_ROOTS")
        self.assertEqual(rb["persisted_phase"], "APPLIED_RESIDUAL_OLD_ROOTS")
        self.assertEqual(_snapshot_tree(self.vault), before_snap)
        self.assertEqual(json.loads(journal_p.read_text(encoding="utf-8"))["phase"], "APPLIED_RESIDUAL_OLD_ROOTS")

    def test_review2_35_empty_dir_link_target_created_verified_and_checked_against_deletion(self) -> None:
        # Case A: empty directory under unregistered project root -> materialized on disk,
        # honest POST_MIGRATION_LINT_WARN (UNREGISTERED_PROJECT_ENTRY), and missing dir fails verify.
        empty_orig = self.vault / "projects" / "empty-original"
        empty_orig.mkdir()
        (self.vault / "templates" / "probe.md").write_text("# Probe\n\n- [dir](../projects/empty-original/)\n", encoding="utf-8")

        dr, plan_p = self._run_batch1(self.vault, self.wdir, self.bdir)
        sha = str(dr["plan_sha256"])
        self.assertIn("02-Projects-项目/empty-original", dr["required_link_dirs"])
        target_dir = self.vault / "02-Projects-项目" / "empty-original"
        self.assertTrue(target_dir.is_dir())

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rt_ok, c_rt = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="apply", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                retire_empty_legacy_roots=True,
            )
        self.assertEqual(c_rt, 0, rt_ok)
        self.assertFalse(rt_ok["migration_complete"])
        probe_after = (self.vault / "05-System-系统" / "Templates-模板" / "probe.md").read_text(encoding="utf-8")
        self.assertIn("[dir](../../02-Projects-项目/empty-original/)", probe_after)
        self.assertTrue(target_dir.is_dir())

        vf_warn, c_vfw = run_refactor_tree(
            str(self.vault), str(self.wdir), str(self.bdir),
            mode="verify", plan_path_str=str(plan_p), expected_plan_sha256=sha,
            today_str="2026-12-26",
        )
        self.assertEqual(c_vfw, 0, vf_warn)
        self.assertEqual(vf_warn["status"], WARN)
        self.assertEqual(vf_warn["reason"], "POST_MIGRATION_LINT_WARN")
        self.assertFalse(vf_warn["migration_complete"])

        # Removing the required empty dir MUST cause verify to fail
        target_dir.rmdir()
        vf_miss, c_vfm = run_refactor_tree(
            str(self.vault), str(self.wdir), str(self.bdir),
            mode="verify", plan_path_str=str(plan_p), expected_plan_sha256=sha,
            today_str="2026-12-26",
        )
        self.assertEqual(c_vfm, 1)
        self.assertEqual(vf_miss["reason"], "REQUIRED_LINK_DIR_MISSING")
        self.assertFalse(vf_miss["migration_complete"])

        # Restore and verify rollback cleans up created V2 dir and recreates old empty dir
        target_dir.mkdir()
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rb, c_rb = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="rollback", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(c_rb, 0, rb)
        self.assertFalse(target_dir.exists())
        self.assertTrue(empty_orig.is_dir())

        # Case B: empty subdir inside registered project -> VERIFIED_COMPLETE True when present,
        # REQUIRED_LINK_DIR_MISSING when deleted.
        v2 = self.work / "v35b"
        w2, b2 = self.work / "w35b", self.work / "b35b"
        shutil.copytree(REPO_ROOT / "vault", v2)
        w2.mkdir()
        b2.mkdir()
        sub_orig = v2 / "projects" / "community" / "empty-sub"
        sub_orig.mkdir()
        (v2 / "templates" / "probe-sub.md").write_text("# Probe\n\n- [dir](../projects/community/empty-sub/)\n", encoding="utf-8")
        dr2, p2 = self._run_batch1(v2, w2, b2)
        sha2 = str(dr2["plan_sha256"])
        sub_dst = v2 / "02-Projects-项目" / "community" / "empty-sub"
        self.assertIn("02-Projects-项目/community/empty-sub", dr2["required_link_dirs"])
        self.assertTrue(sub_dst.is_dir())
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            self.assertEqual(
                run_refactor_tree(
                    str(v2), str(w2), str(b2),
                    mode="apply", plan_path_str=str(p2), expected_plan_sha256=sha2,
                    confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                    retire_empty_legacy_roots=True,
                )[1],
                0,
            )
        vf2_ok, c_vf2 = run_refactor_tree(
            str(v2), str(w2), str(b2),
            mode="verify", plan_path_str=str(p2), expected_plan_sha256=sha2,
            today_str="2026-12-26",
        )
        self.assertEqual(c_vf2, 0, vf2_ok)
        self.assertEqual(vf2_ok["reason"], "VERIFIED_COMPLETE")
        self.assertTrue(vf2_ok["migration_complete"])
        sub_dst.rmdir()
        vf2_miss, c_vf2m = run_refactor_tree(
            str(v2), str(w2), str(b2),
            mode="verify", plan_path_str=str(p2), expected_plan_sha256=sha2,
            today_str="2026-12-26",
        )
        self.assertEqual(c_vf2m, 1)
        self.assertEqual(vf2_miss["reason"], "REQUIRED_LINK_DIR_MISSING")
        self.assertFalse(vf2_miss["migration_complete"])

    def test_review3_32_rollback_interrupted_at_start_still_freezes_same_bytes_reoccupy(self) -> None:
        dr, plan_p = self._run_batch1(self.vault, self.wdir, self.bdir)
        sha = str(dr["plan_sha256"])
        journal_p = self.wdir / f"journal-{dr['batch_id']}.json"
        batch_bdir = self.bdir / str(dr["batch_id"])
        bak_bytes = (batch_bdir / "projects" / "community" / "README.md").read_bytes()
        snap_before_crash = _snapshot_tree(self.vault)

        # Interrupt immediately after ROLLBACK_IN_PROGRESS is truly persisted (no move intent yet).
        real_save = rf_mod._save_journal

        def _crash_after_rb_start(jp: Path, jdata: dict[str, object]):
            res = real_save(jp, jdata)
            if jdata.get("phase") == "ROLLBACK_IN_PROGRESS":
                raise RuntimeError("simulated crash right after ROLLBACK_IN_PROGRESS")
            return res

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            with mock.patch.object(rf_mod, "_save_journal", side_effect=_crash_after_rb_start):
                with self.assertRaisesRegex(RuntimeError, "simulated crash right after ROLLBACK_IN_PROGRESS"):
                    run_refactor_tree(
                        str(self.vault), str(self.wdir), str(self.bdir),
                        mode="rollback", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                        confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                    )

        self.assertEqual(_snapshot_tree(self.vault), snap_before_crash)
        j_mid = json.loads(journal_p.read_text(encoding="utf-8"))
        self.assertEqual(j_mid["phase"], "ROLLBACK_IN_PROGRESS")
        rm_entry = next(m for m in j_mid["moves"] if m["old_rel"] == "projects/community/README.md")
        self.assertEqual(rm_entry["status"], "MOVED_VERIFIED")

        # Reoccupy vacated old path with identical backup bytes -> MUST STILL freeze entire batch.
        old_readme = self.vault / "projects" / "community" / "README.md"
        new_readme = self.vault / "02-Projects-项目" / "community" / "README.md"
        old_readme.write_bytes(bak_bytes)
        snap_after_reoccupy = _snapshot_tree(self.vault)

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rb, c_rb = run_refactor_tree(
                str(self.vault), str(self.wdir), str(self.bdir),
                mode="rollback", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(c_rb, 1)
        self.assertEqual(rb["reason"], "ROLLBACK_CONFLICTS_FROZEN")
        self.assertEqual(rb["reverted_moves"], 0)
        self.assertEqual(rb["reverted_rewrites"], 0)
        self.assertTrue(any(c.get("reason") == "OLD_PATH_REOCCUPIED_CONFLICT" for c in rb["frozen_conflicts"]))
        self.assertTrue(new_readme.is_file())
        self.assertEqual(_snapshot_tree(self.vault), snap_after_reoccupy)
        self.assertEqual((batch_bdir / "projects" / "community" / "README.md").read_bytes(), bak_bytes)

        # Control: genuine per-action ROLLBACK_MOVE_INTENT with same bytes on both sides MUST recover.
        v2, w2, b2 = self.work / "v32r3", self.work / "w32r3", self.work / "b32r3"
        shutil.copytree(REPO_ROOT / "vault", v2)
        w2.mkdir()
        b2.mkdir()
        orig_v2 = _snapshot_tree(v2)
        dr2, p2 = self._run_batch1(v2, w2, b2)
        sha2 = str(dr2["plan_sha256"])
        j2_path = w2 / f"journal-{dr2['batch_id']}.json"
        b2_dir = b2 / str(dr2["batch_id"])
        bak2 = (b2_dir / "projects" / "community" / "README.md").read_bytes()

        def _crash_after_move_intent(jp: Path, jdata: dict[str, object]):
            res = real_save(jp, jdata)
            target_m = next((m for m in jdata.get("moves", []) if m.get("old_rel") == "projects/community/README.md"), None)
            if target_m and target_m.get("status") == "ROLLBACK_MOVE_INTENT":
                raise RuntimeError("simulated crash after ROLLBACK_MOVE_INTENT")
            return res

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            with mock.patch.object(rf_mod, "_save_journal", side_effect=_crash_after_move_intent):
                with self.assertRaisesRegex(RuntimeError, "simulated crash after ROLLBACK_MOVE_INTENT"):
                    run_refactor_tree(
                        str(v2), str(w2), str(b2),
                        mode="rollback", plan_path_str=str(p2), expected_plan_sha256=sha2,
                        confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                    )
        # Simulate crash between writing old_fp and deleting new_fp.
        (v2 / "projects" / "community" / "README.md").write_bytes(bak2)
        self.assertEqual(
            next(m for m in json.loads(j2_path.read_text(encoding="utf-8"))["moves"] if m["old_rel"] == "projects/community/README.md")["status"],
            "ROLLBACK_MOVE_INTENT",
        )
        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            rb2, c_rb2 = run_refactor_tree(
                str(v2), str(w2), str(b2),
                mode="rollback", plan_path_str=str(p2), expected_plan_sha256=sha2,
                confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
            )
        self.assertEqual(c_rb2, 0, rb2)
        self.assertEqual(rb2["reason"], "ROLLED_BACK")
        self.assertEqual(_snapshot_tree(v2), orig_v2)

    def test_review3_34_post_replace_readback_failure_probes_disk_or_unknown(self) -> None:
        dr, plan_p = self._run_batch1(self.vault, self.wdir, self.bdir)
        sha = str(dr["plan_sha256"])
        journal_p = self.wdir / f"journal-{dr['batch_id']}.json"

        # Case A: os.replace succeeds, only the FIRST readback fails -> probe reads real new phase.
        (self.vault / "projects" / "community" / "README.md").write_text("CONFLICT_BYTES\n", encoding="utf-8")
        before_snap = _snapshot_tree(self.vault)
        real_read = rf_mod._read_regular_single_bytes
        real_replace = os.replace
        state = {"replaced": False, "failed_once": False}

        def _track_replace(src, dst):
            res = real_replace(src, dst)
            if Path(dst) == journal_p:
                state["replaced"] = True
            return res

        def _fail_first_journal_read(path: Path, **kw):
            if Path(path) == journal_p and state["replaced"] and not state["failed_once"]:
                state["failed_once"] = True
                return None, "READ_IO_ERR"
            return real_read(path, **kw)

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            with mock.patch("os.replace", side_effect=_track_replace):
                with mock.patch.object(rf_mod, "_read_regular_single_bytes", side_effect=_fail_first_journal_read):
                    rb_a, c_rba = run_refactor_tree(
                        str(self.vault), str(self.wdir), str(self.bdir),
                        mode="rollback", plan_path_str=str(plan_p), expected_plan_sha256=sha,
                        confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                    )
        self.assertEqual(c_rba, 1)
        self.assertEqual(rb_a["reason"], "ROLLBACK_CONFLICTS_FROZEN")
        self.assertFalse(rb_a["journal_saved"])
        self.assertEqual(rb_a["journal_error"], "JOURNAL_READBACK_MISMATCH")
        self.assertEqual(rb_a["attempted_phase"], "ROLLBACK_BLOCKED_CONFLICTS")
        self.assertEqual(rb_a["persisted_phase"], "ROLLBACK_BLOCKED_CONFLICTS")
        self.assertEqual(rb_a["phase"], "ROLLBACK_BLOCKED_CONFLICTS")
        self.assertEqual(_snapshot_tree(self.vault), before_snap)
        self.assertEqual(json.loads(journal_p.read_text(encoding="utf-8"))["phase"], "ROLLBACK_BLOCKED_CONFLICTS")

        # Case B: persistent read failure after replace -> persisted_phase MUST be UNKNOWN.
        v2, w2, b2 = self.work / "v34r3", self.work / "w34r3", self.work / "b34r3"
        shutil.copytree(REPO_ROOT / "vault", v2)
        w2.mkdir()
        b2.mkdir()
        dr2, p2 = self._run_batch1(v2, w2, b2)
        sha2 = str(dr2["plan_sha256"])
        j2_path = w2 / f"journal-{dr2['batch_id']}.json"
        (v2 / "projects" / "community" / "README.md").write_text("CONFLICT_BYTES_2\n", encoding="utf-8")
        snap2 = _snapshot_tree(v2)
        state2 = {"replaced": False}

        def _track_replace2(src, dst):
            res = real_replace(src, dst)
            if Path(dst) == j2_path:
                state2["replaced"] = True
            return res

        def _fail_all_reads_after_replace(path: Path, **kw):
            if Path(path) == j2_path and state2["replaced"]:
                return None, "READ_IO_ERR"
            return real_read(path, **kw)

        with mock.patch.object(rf_mod, "run_check_locks", return_value=_locks_pass()):
            with mock.patch("os.replace", side_effect=_track_replace2):
                with mock.patch.object(rf_mod, "_read_regular_single_bytes", side_effect=_fail_all_reads_after_replace):
                    rb_b, c_rbb = run_refactor_tree(
                        str(v2), str(w2), str(b2),
                        mode="rollback", plan_path_str=str(p2), expected_plan_sha256=sha2,
                        confirm_single_writer=True, confirm_sync_idle=True, confirm_backup_verified=True,
                    )
        self.assertEqual(c_rbb, 1)
        self.assertEqual(rb_b["reason"], "ROLLBACK_CONFLICTS_FROZEN")
        self.assertFalse(rb_b["journal_saved"])
        self.assertEqual(rb_b["journal_error"], "JOURNAL_READBACK_MISMATCH")
        self.assertEqual(rb_b["attempted_phase"], "ROLLBACK_BLOCKED_CONFLICTS")
        self.assertEqual(rb_b["persisted_phase"], "UNKNOWN")
        self.assertEqual(rb_b["phase"], "UNKNOWN")
        self.assertEqual(_snapshot_tree(v2), snap2)


if __name__ == "__main__":
    unittest.main()
