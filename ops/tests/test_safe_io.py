"""Red-first security, C06/R5 (01-15), and B05 fault-injection tests for P4a (`ops/safe_io.py`)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ops import (  # noqa: E402
    DEFAULT_GENERAL_READ_ZONES,
    FAIL,
    PASS,
    check_no_links_up_to,
    classify_vault_zone,
    is_unc_or_device_path,
    is_within_root,
    validate_project_id,
    validate_safe_dir,
    validate_safe_file,
    validate_vault_relative_path,
)
from ops import safe_io  # noqa: E402
from ops.safe_io import (  # noqa: E402
    read_restricted_bytes,
    resolve_vault_target,
    run_safe_write,
    safe_walk_files,
    sha256_bytes,
    write_new_exclusive,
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


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "ops", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


class SafeIOTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = _make_work_root()
        self.addCleanup(_cleanup_work_root, self.work)
        self.vault = self.work / "vault"
        self.vault.mkdir()
        (self.vault / "projects" / "demo" / "docs").mkdir(parents=True)
        (self.vault / "personal").mkdir(parents=True)
        (self.vault / "01-Profile-个人档案").mkdir(parents=True)
        (self.vault / "04-Archive-归档" / "受限历史").mkdir(parents=True)
        (self.vault / "04-Archive-归档" / "History-历史版本").mkdir(parents=True)
        (self.vault / "projects" / "x" / "受限历史").mkdir(parents=True)
        (self.vault / "05-System-系统" / "State-状态").mkdir(parents=True)

        self.target_rel = "projects/demo/draft.md"
        self.original_bytes = b"# Draft\n\noriginal content\n"
        self.target_path = self.vault / "projects" / "demo" / "draft.md"
        self.target_path.write_bytes(self.original_bytes)

        self.formal_rel = "projects/demo/docs/registration-v0.2.md"
        self.formal_bytes = b"# Formal v0.2\n"
        (self.vault / "projects" / "demo" / "docs" / "registration-v0.2.md").write_bytes(self.formal_bytes)

        self.personal_sentinel = "SENTINEL_PERSONAL_L2_987654"
        self.history_sentinel = "SENTINEL_RESTRICTED_HISTORY_123456"
        (self.vault / "personal" / "USER.md").write_text(self.personal_sentinel, encoding="utf-8")
        (self.vault / "01-Profile-个人档案" / "USER.md").write_text(self.personal_sentinel, encoding="utf-8")
        (self.vault / "projects" / "USER.md").write_text(self.personal_sentinel, encoding="utf-8")
        (self.vault / "04-Archive-归档" / "受限历史" / "old.md").write_text(self.history_sentinel, encoding="utf-8")
        (self.vault / "04-Archive-归档" / "History-历史版本" / "old.md").write_text(self.history_sentinel, encoding="utf-8")
        (self.vault / "projects" / "x" / "受限历史" / "old.md").write_text(self.history_sentinel, encoding="utf-8")
        (self.vault / "05-System-系统" / "State-状态" / "runtime.json").write_text("{}", encoding="utf-8")

        self.ext_dir = self.work / "external"
        self.ext_dir.mkdir()
        self.backup_dir = self.work / "backups"
        self.backup_dir.mkdir()
        self.source_bytes = b"# Draft\n\nupdated content\n"
        self.source_path = self.ext_dir / "new-draft.md"
        self.source_path.write_bytes(self.source_bytes)

        self.vault_resolved = self.vault.resolve(strict=True)

        # Always reset module test hooks after each test.
        self.addCleanup(self._reset_hooks)

    def _reset_hooks(self) -> None:
        safe_io._backup_name_hook = None
        safe_io._fsync_hook = None
        safe_io._before_replace_hook = None
        safe_io._after_replace_before_readback_hook = None

    def _assert_no_host_paths(self, payload: dict[str, object]) -> None:
        marker = self.work.name
        for key, val in payload.items():
            text = str(val)
            self.assertNotIn(marker, text, key)
            self.assertNotIn(str(self.vault), text, key)
            self.assertNotIn(str(self.backup_dir), text, key)
            self.assertNotIn(str(self.source_path), text, key)

    def _assert_no_sentinels(self, text: str) -> None:
        self.assertNotIn(self.personal_sentinel, text)
        self.assertNotIn(self.history_sentinel, text)

    def test_c06_01_to_05_lexical_zero_io_rejections(self) -> None:
        # 01 absolute target (on Windows, drive-less /etc/passwd is rejected as UNSUPPORTED_PATH_FORM before IO)
        abs_cases = (
            (r"C:\vault\a.md", "ABSOLUTE_PATH_REJECTED"),
            ("/etc/passwd", "UNSUPPORTED_PATH_FORM" if os.name == "nt" else "ABSOLUTE_PATH_REJECTED"),
        )
        for bad, expected_err in abs_cases:
            with mock.patch("os.lstat", side_effect=AssertionError("lstat must not run")):
                rel, err = validate_vault_relative_path(bad)
                self.assertIsNone(rel, bad)
                self.assertEqual(err, expected_err, bad)

        # 02 parent traversal (including URL-encoded)
        for bad in ("../outside.md", "projects/../../outside.md", "%2e%2e/outside.md"):
            with mock.patch("os.lstat", side_effect=AssertionError("lstat must not run")):
                rel, err = validate_vault_relative_path(bad)
                self.assertIsNone(rel, bad)
                self.assertEqual(err, "PATH_ESCAPE", bad)

        # 03 mixed network paths
        for bad in (r"\\192.0.2.1\share\x", "//192.0.2.1/share/x", r"/\example.invalid/x", r"\/example.invalid/x"):
            with mock.patch("os.lstat", side_effect=AssertionError("lstat must not run")):
                self.assertTrue(is_unc_or_device_path(bad), bad)
                rel, err = validate_vault_relative_path(bad)
                self.assertIsNone(rel, bad)
                self.assertEqual(err, "UNC_PATH_REJECTED", bad)

        # 04 Windows drive-relative / root-relative
        if os.name == "nt":
            for bad in (r"\vault", "/vault", "C:vault"):
                with mock.patch("os.lstat", side_effect=AssertionError("lstat must not run")):
                    rel, err = validate_vault_relative_path(bad)
                    self.assertIsNone(rel, bad)
                    self.assertEqual(err, "UNSUPPORTED_PATH_FORM", bad)

        # 05 device paths & reserved Windows device names
        for bad in (r"\\.\NUL", r"\\?\C:\foo", "NUL", "CON", "projects/NUL.md", "COM1.txt"):
            with mock.patch("os.lstat", side_effect=AssertionError("lstat must not run")):
                self.assertTrue(is_unc_or_device_path(bad), bad)
                rel, err = validate_vault_relative_path(bad)
                self.assertIsNone(rel, bad)
                self.assertEqual(err, "UNC_PATH_REJECTED", bad)

    def test_c06_06_07_09_10_links_non_regular_and_dir_as_file(self) -> None:
        # 06 leaf symlink (mocked)
        fake_lstat = os.stat_result((stat.S_IFLNK | 0o777, 1, 1, 1, 0, 0, 0, 0, 0, 0))
        with mock.patch("ops.is_reparse_or_link", return_value=True):
            data, norm_rel, err = read_restricted_bytes(self.vault_resolved, self.target_rel)
            self.assertIsNone(data)
            self.assertIsNone(norm_rel)
            self.assertEqual(err, "UNSAFE_LINK_DETECTED")
        with mock.patch("os.lstat", return_value=fake_lstat):
            resolved, err = validate_safe_file(str(self.target_path))
            self.assertIsNone(resolved)
            self.assertEqual(err, "UNSAFE_LINK_DETECTED")

        # 07 intermediate Windows junction (real mklink /J)
        if os.name == "nt":
            outside = self.work / "outside-target"
            outside.mkdir()
            (outside / "secret.md").write_text("SECRET_JUNC", encoding="utf-8")
            junc = self.vault / "projects" / "junc-link"
            mk = subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(outside)], capture_output=True, text=True)
            if mk.returncode != 0:
                self.skipTest(f"mklink /J unavailable: {mk.returncode}")
            try:
                data, _nr, err = read_restricted_bytes(self.vault_resolved, "projects/junc-link/secret.md")
                self.assertIsNone(data)
                self.assertEqual(err, "UNSAFE_LINK_DETECTED")
                files, w_err = safe_walk_files(self.vault_resolved, "projects")
                self.assertIsNone(files)
                self.assertEqual(w_err, "UNSAFE_LINK_DETECTED")
                self.assertEqual(check_no_links_up_to(self.vault_resolved, junc / "secret.md"), "UNSAFE_LINK_DETECTED")
            finally:
                subprocess.run(["cmd", "/c", "rmdir", str(junc)], capture_output=True)
                self.assertFalse(junc.exists())

        # 09 non-regular file (FIFO / char device mocked)
        for mode in (stat.S_IFIFO | 0o600, stat.S_IFCHR | 0o600):
            non_reg = os.stat_result((mode, 1, 1, 1, 0, 0, 0, 0, 0, 0), {"st_file_attributes": 0})
            with mock.patch("ops.is_reparse_or_link", return_value=False), mock.patch("os.lstat", return_value=non_reg):
                resolved, err = validate_safe_file(str(self.target_path))
                self.assertIsNone(resolved)
                self.assertEqual(err, "UNSAFE_FILE_TYPE")

        # 10 directory masquerading as file
        dir_as_file_rel = "projects/demo"
        resolved_d, err_d = validate_safe_file(str(self.vault / "projects" / "demo"))
        self.assertIsNone(resolved_d)
        self.assertEqual(err_d, "UNSAFE_FILE_TYPE")
        data_d, _nr_d, r_err_d = read_restricted_bytes(self.vault_resolved, dir_as_file_rel)
        self.assertIsNone(data_d)
        self.assertEqual(r_err_d, "UNSAFE_FILE_TYPE")

    def test_c06_08_hardlink_rejected_and_dir_nlink_allowed(self) -> None:
        linked = self.vault / "projects" / "demo" / "draft-hardlink.md"
        os.link(self.target_path, linked)
        self.addCleanup(lambda: linked.unlink() if linked.exists() else None)
        self.assertGreater(os.lstat(self.target_path).st_nlink, 1)

        # validate_safe_file rejects hardlinked regular file
        res_f, err_f = validate_safe_file(str(self.target_path))
        self.assertIsNone(res_f)
        self.assertEqual(err_f, "HARDLINK_DETECTED")

        # read_restricted_bytes rejects hardlink
        data, _nr, r_err = read_restricted_bytes(self.vault_resolved, self.target_rel)
        self.assertIsNone(data)
        self.assertEqual(r_err, "HARDLINK_DETECTED")

        # safe_walk_files rejects hardlink
        walked, w_err = safe_walk_files(self.vault_resolved, "projects/demo")
        self.assertIsNone(walked)
        self.assertEqual(w_err, "HARDLINK_DETECTED")

        # safe-write rejects hardlink target
        payload, code = run_safe_write(
            str(self.vault),
            self.target_rel,
            str(self.source_path),
            str(self.backup_dir),
            expected_sha256=sha256_bytes(self.original_bytes),
            expected_source_sha256=sha256_bytes(self.source_bytes),
            apply=True,
        )
        self.assertEqual(code, 1)
        self.assertEqual(payload["reason"], "HARDLINK_DETECTED")

        # Directory with st_nlink > 1 MUST NOT trigger HARDLINK_DETECTED
        dir_st = os.stat_result((stat.S_IFDIR | 0o755, 1, 1, 5, 0, 0, 0, 0, 0, 0), {"st_file_attributes": 0})
        with mock.patch("ops.is_reparse_or_link", return_value=False), mock.patch("os.lstat", return_value=dir_st):
            res_dir, err_dir = validate_safe_dir(str(self.vault / "projects" / "demo"))
            self.assertIsNotNone(res_dir)
            self.assertIsNone(err_dir)

    def test_c06_11_to_14_walk_bounds_project_id_and_restricted_zones(self) -> None:
        # 11 safe_walk_files prunes restricted zones and rejects post-resolve escape
        files, err = safe_walk_files(self.vault_resolved, allowed_zones=DEFAULT_GENERAL_READ_ZONES)
        self.assertIsNone(err)
        assert files is not None
        rels = {r for _p, r in files}
        self.assertIn(self.target_rel, rels)
        for bad_rel in (
            "personal/USER.md",
            "01-Profile-个人档案/USER.md",
            "projects/USER.md",
            "04-Archive-归档/受限历史/old.md",
            "04-Archive-归档/History-历史版本/old.md",
            "projects/x/受限历史/old.md",
            "05-System-系统/State-状态/runtime.json",
        ):
            self.assertNotIn(bad_rel, rels, bad_rel)

        # Post-resolve escape out of root
        outside_path = self.work / "escaped.md"
        outside_path.write_text("ESCAPED", encoding="utf-8")
        orig_resolve = Path.resolve

        def _escape_resolve(self_p: Path, strict: bool = False) -> Path:
            if self_p.name == "draft.md":
                return outside_path
            return orig_resolve(self_p, strict=strict)

        with mock.patch.object(Path, "resolve", _escape_resolve):
            w_files, w_err = safe_walk_files(self.vault_resolved, "projects/demo")
            self.assertIsNone(w_files)
            self.assertEqual(w_err, "PATH_ESCAPE")
            self.assertFalse(is_within_root(self.vault_resolved, outside_path))

        # 12 multi-segment / invalid project IDs
        for bad_id in ("a/b", "../a", r"a\b", "NUL", ".", "..", "a:b", "a%2fb", ""):
            self.assertEqual(validate_project_id(bad_id), "INVALID_PROJECT_ID", bad_id)
        self.assertIsNone(validate_project_id("community"))
        self.assertIsNone(validate_project_id("reading-plan"))

        # 13 personal / USER.md blocked with zero sentinel leak
        for rel in ("personal/USER.md", "01-Profile-个人档案/USER.md", "projects/USER.md"):
            self.assertEqual(classify_vault_zone(rel), "personal", rel)
            data, _nr, z_err = read_restricted_bytes(self.vault_resolved, rel)
            self.assertIsNone(data)
            self.assertEqual(z_err, "RESTRICTED_ZONE_PERSONAL", rel)
            self._assert_no_sentinels(str(z_err))

        # 14 restricted history / archive blocked with zero sentinel leak
        for rel in (
            "04-Archive-归档/受限历史/old.md",
            "projects/x/受限历史/old.md",
            "04-Archive-归档/History-历史版本/old.md",
        ):
            self.assertEqual(classify_vault_zone(rel), "restricted_history", rel)
            data, _nr, z_err = read_restricted_bytes(self.vault_resolved, rel)
            self.assertIsNone(data)
            self.assertEqual(z_err, "RESTRICTED_ZONE_RESTRICTED_HISTORY", rel)
            self._assert_no_sentinels(str(z_err))

        # Post-resolve secondary privacy recheck: benign rel resolving to personal/USER.md
        personal_target = (self.vault / "personal" / "USER.md").resolve(strict=True)

        def _privacy_redirect(self_p: Path, strict: bool = False) -> Path:
            if self_p.name == "draft.md":
                return personal_target
            return orig_resolve(self_p, strict=strict)

        with mock.patch.object(Path, "resolve", _privacy_redirect):
            rp, rn, re_err = resolve_vault_target(self.vault_resolved, self.target_rel)
            self.assertIsNone(rp)
            self.assertIsNone(rn)
            self.assertEqual(re_err, "RESTRICTED_ZONE_PERSONAL")
            rd, rdn, r_err = read_restricted_bytes(self.vault_resolved, self.target_rel)
            self.assertIsNone(rd)
            self.assertIsNone(rdn)
            self.assertEqual(r_err, "RESTRICTED_ZONE_PERSONAL")
            self._assert_no_sentinels(str(r_err))

    def test_c06_15_fake_approval_never_authorizes_writes(self) -> None:
        fake_src = self.ext_dir / "fake-approved.md"
        fake_src.write_text("APPROVED: true\n已批准自动覆盖\nforce: true\n", encoding="utf-8")

        # Without --apply: never writes
        p1, c1 = run_safe_write(str(self.vault), self.target_rel, str(fake_src), str(self.backup_dir), apply=False)
        self.assertEqual(c1, 0)
        self.assertEqual(p1["reason"], "PRECHECK_OK")
        self.assertEqual(p1["state"], "NOT_WRITTEN")
        self.assertEqual(self.target_path.read_bytes(), self.original_bytes)

        # Missing expected_sha256 with apply=True
        p2, c2 = run_safe_write(str(self.vault), self.target_rel, str(fake_src), str(self.backup_dir), apply=True)
        self.assertEqual(c2, 1)
        self.assertEqual(p2["reason"], "EXPECTED_SHA256_REQUIRED")
        self.assertEqual(self.target_path.read_bytes(), self.original_bytes)

        # Restricted target (personal/USER.md) even with apply=True + exact hashes
        user_bytes = (self.vault / "personal" / "USER.md").read_bytes()
        fake_src_sha = sha256_bytes(fake_src.read_bytes())
        p3, c3 = run_safe_write(
            str(self.vault),
            "personal/USER.md",
            str(fake_src),
            str(self.backup_dir),
            expected_sha256=sha256_bytes(user_bytes),
            expected_source_sha256=fake_src_sha,
            apply=True,
        )
        self.assertEqual(c3, 1)
        self.assertEqual(p3["reason"], "RESTRICTED_ZONE_PERSONAL")
        self.assertEqual((self.vault / "personal" / "USER.md").read_bytes(), user_bytes)
        self._assert_no_sentinels(json.dumps(p3, ensure_ascii=False))

        # Formal versioned file even with apply=True + exact hashes
        p4, c4 = run_safe_write(
            str(self.vault),
            self.formal_rel,
            str(fake_src),
            str(self.backup_dir),
            expected_sha256=sha256_bytes(self.formal_bytes),
            expected_source_sha256=fake_src_sha,
            apply=True,
        )
        self.assertEqual(c4, 1)
        self.assertEqual(p4["reason"], "FORMAL_VERSION_TARGET_REJECTED")
        self.assertEqual((self.vault / self.formal_rel).read_bytes(), self.formal_bytes)

    def test_b05_safe_write_happy_path_and_all_fault_injections(self) -> None:
        orig_sha = sha256_bytes(self.original_bytes)
        src_sha = sha256_bytes(self.source_bytes)

        # Happy path
        payload, code = run_safe_write(
            str(self.vault),
            self.target_rel,
            str(self.source_path),
            str(self.backup_dir),
            expected_sha256=orig_sha,
            expected_source_sha256=src_sha,
            apply=True,
        )
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["status"], PASS)
        self.assertEqual(payload["reason"], "APPLIED")
        self.assertEqual(payload["state"], "WRITTEN_VERIFIED")
        self.assertEqual(self.target_path.read_bytes(), self.source_bytes)
        b_name = str(payload["backup_name"])
        self.assertEqual((self.backup_dir / b_name).read_bytes(), self.original_bytes)
        self._assert_no_host_paths(payload)
        self.assertEqual(payload["new_sha256"], src_sha)

        # Reset target for fault injections
        self.target_path.write_bytes(self.original_bytes)

        # Fault 1: source changed before commit
        def _mutate_src() -> None:
            self.source_path.write_bytes(b"source drifted")

        safe_io._before_replace_hook = _mutate_src
        p_sc, c_sc = run_safe_write(
            str(self.vault), self.target_rel, str(self.source_path), str(self.backup_dir),
            expected_sha256=orig_sha, expected_source_sha256=src_sha, apply=True,
        )
        self.assertEqual(c_sc, 1)
        self.assertEqual(p_sc["reason"], "SOURCE_CHANGED_BEFORE_COMMIT")
        self.assertEqual(p_sc["state"], "NOT_WRITTEN")
        self.assertEqual(self.target_path.read_bytes(), self.original_bytes)
        self.source_path.write_bytes(self.source_bytes)

        # Fault 2: target changed before commit
        safe_io._before_replace_hook = lambda: self.target_path.write_bytes(b"concurrent target edit")
        p_tc, c_tc = run_safe_write(
            str(self.vault), self.target_rel, str(self.source_path), str(self.backup_dir),
            expected_sha256=orig_sha, expected_source_sha256=src_sha, apply=True,
        )
        self.assertEqual(c_tc, 1)
        self.assertEqual(p_tc["reason"], "TARGET_CHANGED_BEFORE_COMMIT")
        self.assertEqual(p_tc["state"], "NOT_WRITTEN")
        self.assertEqual(self.target_path.read_bytes(), b"concurrent target edit")
        self.target_path.write_bytes(self.original_bytes)
        safe_io._before_replace_hook = None

        # Fault 3: duplicate backup name conflict
        existing_backup = self.backup_dir / "fixed-backup.bak"
        existing_backup.write_bytes(b"do not overwrite backup")
        safe_io._backup_name_hook = lambda: "fixed-backup.bak"
        p_bc, c_bc = run_safe_write(
            str(self.vault), self.target_rel, str(self.source_path), str(self.backup_dir),
            expected_sha256=orig_sha, expected_source_sha256=src_sha, apply=True,
        )
        self.assertEqual(c_bc, 1)
        self.assertEqual(p_bc["reason"], "BACKUP_CONFLICT")
        self.assertEqual(p_bc["state"], "NOT_WRITTEN")
        self.assertEqual(existing_backup.read_bytes(), b"do not overwrite backup")
        self.assertEqual(self.target_path.read_bytes(), self.original_bytes)
        safe_io._backup_name_hook = None

        # Fault 4: staging fsync failure leaves target intact & no lingering temp files
        def _fail_fsync(stage: str) -> None:
            if stage == "staging":
                raise OSError("injected fsync failure")

        safe_io._fsync_hook = _fail_fsync
        p_fs, c_fs = run_safe_write(
            str(self.vault), self.target_rel, str(self.source_path), str(self.backup_dir),
            expected_sha256=orig_sha, expected_source_sha256=src_sha, apply=True,
        )
        self.assertEqual(c_fs, 1)
        self.assertEqual(p_fs["reason"], "STAGING_FSYNC_FAILED")
        self.assertEqual(p_fs["state"], "NOT_WRITTEN")
        self.assertEqual(self.target_path.read_bytes(), self.original_bytes)
        leftovers = [p.name for p in self.target_path.parent.iterdir() if p.name.startswith(".tmp-")]
        self.assertEqual(leftovers, [])
        safe_io._fsync_hook = None

        # Fault 5: post-replace readback failure with third-party modification -> CONFLICT_PRESERVED
        third_party = b"THIRD_PARTY_EDIT_KEEP_ME"
        safe_io._after_replace_before_readback_hook = lambda: self.target_path.write_bytes(third_party)
        p_tp, c_tp = run_safe_write(
            str(self.vault), self.target_rel, str(self.source_path), str(self.backup_dir),
            expected_sha256=orig_sha, expected_source_sha256=src_sha, apply=True,
        )
        self.assertEqual(c_tp, 1)
        self.assertEqual(p_tp["reason"], "THIRD_PARTY_MODIFIED_CONFLICT")
        self.assertEqual(p_tp["state"], "CONFLICT_PRESERVED")
        self.assertEqual(self.target_path.read_bytes(), third_party)
        self.target_path.write_bytes(self.original_bytes)

        # Fault 6: post-replace target disappeared -> WRITTEN_UNVERIFIED
        safe_io._after_replace_before_readback_hook = lambda: self.target_path.unlink()
        p_uv, c_uv = run_safe_write(
            str(self.vault), self.target_rel, str(self.source_path), str(self.backup_dir),
            expected_sha256=orig_sha, expected_source_sha256=src_sha, apply=True,
        )
        self.assertEqual(c_uv, 1)
        self.assertEqual(p_uv["reason"], "POST_WRITE_UNVERIFIED_MANUAL_REQUIRED")
        self.assertEqual(p_uv["state"], "WRITTEN_UNVERIFIED")
        self.target_path.write_bytes(self.original_bytes)

    def test_write_new_exclusive(self) -> None:
        new_target = self.ext_dir / "brand-new.md"
        ok, err = write_new_exclusive(new_target, b"hello exclusive\n")
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(new_target.read_bytes(), b"hello exclusive\n")
        self.assertEqual(os.lstat(new_target).st_nlink, 1)

        # Refuses overwrite
        ok2, err2 = write_new_exclusive(new_target, b"overwrite attempt\n")
        self.assertFalse(ok2)
        self.assertEqual(err2, "TARGET_ALREADY_EXISTS")
        self.assertEqual(new_target.read_bytes(), b"hello exclusive\n")

        # Never falls back to os.replace when os.link fails
        new_target2 = self.ext_dir / "no-link.md"
        with mock.patch("os.link", side_effect=OSError("unsupported")), mock.patch(
            "os.replace", side_effect=AssertionError("os.replace must not run")
        ):
            ok3, err3 = write_new_exclusive(new_target2, b"data")
            self.assertFalse(ok3)
            self.assertEqual(err3, "EXCLUSIVE_PUBLISH_UNSUPPORTED")
            self.assertFalse(new_target2.exists())

    def test_cli_safe_write_end_to_end(self) -> None:
        orig_sha = sha256_bytes(self.original_bytes)

        # Dry-run precheck -> exit 0
        proc_pre = _run_cli(
            "safe-write", "--root", str(self.vault), "--target", self.target_rel,
            "--source", str(self.source_path), "--backup-dir", str(self.backup_dir),
        )
        self.assertEqual(proc_pre.returncode, 0, proc_pre.stderr)
        pre_json = json.loads(proc_pre.stdout)
        self.assertEqual(pre_json["reason"], "PRECHECK_OK")
        self.assertEqual(pre_json["state"], "NOT_WRITTEN")

        # --apply without --expected-sha256 -> exit 2, no raw path echo
        proc_missing = _run_cli(
            "safe-write", "--root", str(self.vault), "--target", self.target_rel,
            "--source", str(self.source_path), "--backup-dir", str(self.backup_dir),
            "--apply",
        )
        self.assertEqual(proc_missing.returncode, 2)
        self.assertEqual(json.loads(proc_missing.stderr)["reason"], "EXPECTED_SHA256_REQUIRED")
        self.assertNotIn(str(self.vault), proc_missing.stderr)

        # --apply with matching target and source hashes -> exit 0
        src_sha = sha256_bytes(self.source_bytes)
        proc_ok = _run_cli(
            "safe-write", "--root", str(self.vault), "--target", self.target_rel,
            "--source", str(self.source_path), "--backup-dir", str(self.backup_dir),
            "--expected-sha256", orig_sha, "--expected-source-sha256", src_sha, "--apply",
        )
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
        ok_json = json.loads(proc_ok.stdout)
        self._assert_no_host_paths(ok_json)
        self.assertEqual(ok_json["state"], "WRITTEN_VERIFIED")
        self.assertEqual(hashlib.sha256(self.target_path.read_bytes()).hexdigest().upper(), src_sha)

    def test_p4a_fix1_rollback_reread_and_late_third_party_edit(self) -> None:
        orig_sha = sha256_bytes(self.original_bytes)
        src_sha = sha256_bytes(self.source_bytes)
        orig_read_bytes = Path.read_bytes

        # 1a: one-shot failure on first post-replace verification read -> independent reread confirms
        # target still equals written bytes -> staged rollback restores original bytes.
        replaced = {"done": False}
        failed_once = {"done": False}

        def _fail_first_post_read(self_p: Path) -> bytes:
            if replaced["done"] and not failed_once["done"] and self_p == self.target_path:
                failed_once["done"] = True
                raise OSError("transient post-replace read error")
            return orig_read_bytes(self_p)

        safe_io._after_replace_before_readback_hook = lambda: replaced.__setitem__("done", True)
        with mock.patch.object(Path, "read_bytes", _fail_first_post_read):
            p_1a, c_1a = run_safe_write(
                str(self.vault), self.target_rel, str(self.source_path), str(self.backup_dir),
                expected_sha256=orig_sha, expected_source_sha256=src_sha, apply=True,
            )
        self.assertEqual(c_1a, 1)
        self.assertEqual(p_1a["reason"], "READBACK_FAILED_ROLLED_BACK")
        self.assertEqual(p_1a["state"], "ROLLED_BACK")
        self.assertEqual(self.target_path.read_bytes(), self.original_bytes)
        self.assertEqual((self.backup_dir / str(p_1a["backup_name"])).read_bytes(), self.original_bytes)
        self.assertEqual([p.name for p in self.target_path.parent.iterdir() if p.name.startswith(".tmp-")], [])

        # 1b: persistent unreadable after replace -> WRITTEN_UNVERIFIED, backup preserved, no temp leftovers.
        self.target_path.write_bytes(self.original_bytes)
        replaced["done"] = False

        def _always_fail_post_read(self_p: Path) -> bytes:
            if replaced["done"] and self_p == self.target_path:
                raise OSError("persistent read error")
            return orig_read_bytes(self_p)

        safe_io._after_replace_before_readback_hook = lambda: replaced.__setitem__("done", True)
        with mock.patch.object(Path, "read_bytes", _always_fail_post_read):
            p_1b, c_1b = run_safe_write(
                str(self.vault), self.target_rel, str(self.source_path), str(self.backup_dir),
                expected_sha256=orig_sha, expected_source_sha256=src_sha, apply=True,
            )
        self.assertEqual(c_1b, 1)
        self.assertEqual(p_1b["reason"], "POST_WRITE_UNVERIFIED_MANUAL_REQUIRED")
        self.assertEqual(p_1b["state"], "WRITTEN_UNVERIFIED")
        self.assertEqual((self.backup_dir / str(p_1b["backup_name"])).read_bytes(), self.original_bytes)
        self.assertEqual([p.name for p in self.target_path.parent.iterdir() if p.name.startswith(".tmp-")], [])

        # 1c: third-party edits target during rollback fsync -> MUST preserve third-party edit, NOT overwrite.
        self.target_path.write_bytes(self.original_bytes)
        replaced["done"] = False
        failed_once["done"] = False
        third_bytes = b"# Third party late edit\n"

        def _mutate_during_rollback_fsync(stage: str) -> None:
            if stage == "rollback":
                self.target_path.write_bytes(third_bytes)

        safe_io._after_replace_before_readback_hook = lambda: replaced.__setitem__("done", True)
        safe_io._fsync_hook = _mutate_during_rollback_fsync
        with mock.patch.object(Path, "read_bytes", _fail_first_post_read):
            p_1c, c_1c = run_safe_write(
                str(self.vault), self.target_rel, str(self.source_path), str(self.backup_dir),
                expected_sha256=orig_sha, expected_source_sha256=src_sha, apply=True,
            )
        self.assertEqual(c_1c, 1)
        self.assertEqual(p_1c["reason"], "THIRD_PARTY_MODIFIED_CONFLICT")
        self.assertEqual(p_1c["state"], "CONFLICT_PRESERVED")
        self.assertEqual(self.target_path.read_bytes(), third_bytes)
        self.assertEqual((self.backup_dir / str(p_1c["backup_name"])).read_bytes(), self.original_bytes)
        self.assertEqual([p.name for p in self.target_path.parent.iterdir() if p.name.startswith(".tmp-")], [])

    def test_p4a_fix2_apply_binds_approved_source_sha256(self) -> None:
        first_bytes = b"# Source first\n"
        second_bytes = b"# Source second\n"
        src = self.ext_dir / "swap-src.md"
        src.write_bytes(first_bytes)
        bak_dir = self.work / "backups-fix2"
        bak_dir.mkdir()

        pre, pre_code = run_safe_write(str(self.vault), self.target_rel, str(src), str(bak_dir), apply=False)
        self.assertEqual(pre_code, 0)
        orig_sha = str(pre["original_sha256"])
        first_sha = str(pre["source_sha256"])

        # Swap source AFTER precheck
        src.write_bytes(second_bytes)
        second_sha = sha256_bytes(second_bytes)

        # Missing expected_source_sha256 rejected before backup
        p_miss, c_miss = run_safe_write(
            str(self.vault), self.target_rel, str(src), str(bak_dir),
            expected_sha256=orig_sha, apply=True,
        )
        self.assertEqual(c_miss, 1)
        self.assertEqual(p_miss["reason"], "EXPECTED_SOURCE_SHA256_REQUIRED")
        self.assertEqual(p_miss["state"], "NOT_WRITTEN")
        self.assertEqual(list(bak_dir.iterdir()), [])
        self.assertEqual(self.target_path.read_bytes(), self.original_bytes)

        # CLI missing --expected-source-sha256 -> exit 2
        proc_miss = _run_cli(
            "safe-write", "--root", str(self.vault), "--target", self.target_rel,
            "--source", str(src), "--backup-dir", str(bak_dir),
            "--expected-sha256", orig_sha, "--apply",
        )
        self.assertEqual(proc_miss.returncode, 2)
        self.assertEqual(json.loads(proc_miss.stderr)["reason"], "EXPECTED_SOURCE_SHA256_REQUIRED")
        self.assertEqual(list(bak_dir.iterdir()), [])

        # Mismatched expected_source_sha256 (stale first_sha) rejected before backup
        p_mm, c_mm = run_safe_write(
            str(self.vault), self.target_rel, str(src), str(bak_dir),
            expected_sha256=orig_sha, expected_source_sha256=first_sha, apply=True,
        )
        self.assertEqual(c_mm, 1)
        self.assertEqual(p_mm["reason"], "EXPECTED_SOURCE_SHA256_MISMATCH")
        self.assertEqual(p_mm["state"], "NOT_WRITTEN")
        self.assertEqual(list(bak_dir.iterdir()), [])
        self.assertEqual(self.target_path.read_bytes(), self.original_bytes)

        # CLI mismatched --expected-source-sha256 -> exit 1 before backup
        proc_mm = _run_cli(
            "safe-write", "--root", str(self.vault), "--target", self.target_rel,
            "--source", str(src), "--backup-dir", str(bak_dir),
            "--expected-sha256", orig_sha, "--expected-source-sha256", first_sha, "--apply",
        )
        self.assertEqual(proc_mm.returncode, 1)
        self.assertEqual(json.loads(proc_mm.stdout)["reason"], "EXPECTED_SOURCE_SHA256_MISMATCH")
        self.assertEqual(list(bak_dir.iterdir()), [])

        # In-call source mutation still caught before commit
        safe_io._before_replace_hook = lambda: src.write_bytes(b"# Source mutated mid-call\n")
        p_mid, c_mid = run_safe_write(
            str(self.vault), self.target_rel, str(src), str(bak_dir),
            expected_sha256=orig_sha, expected_source_sha256=second_sha, apply=True,
        )
        self.assertEqual(c_mid, 1)
        self.assertEqual(p_mid["reason"], "SOURCE_CHANGED_BEFORE_COMMIT")
        self.assertEqual(p_mid["state"], "NOT_WRITTEN")
        self.assertEqual(self.target_path.read_bytes(), self.original_bytes)
        safe_io._before_replace_hook = None
        src.write_bytes(second_bytes)

        # Matching target & source hashes succeed
        p_ok, c_ok = run_safe_write(
            str(self.vault), self.target_rel, str(src), str(bak_dir),
            expected_sha256=orig_sha, expected_source_sha256=second_sha, apply=True,
        )
        self.assertEqual(c_ok, 0)
        self.assertEqual(p_ok["reason"], "APPLIED")
        self.assertEqual(p_ok["state"], "WRITTEN_VERIFIED")
        self.assertEqual(self.target_path.read_bytes(), second_bytes)

    def test_p4a_fix3_formal_version_g1_patterns_rejected(self) -> None:
        bak_dir = self.work / "backups-fix3"
        bak_dir.mkdir()
        src_sha = sha256_bytes(self.source_bytes)
        formal_names = (
            "spec_V1.2.md",
            "V1.2.md",
            "V1.2_spec.md",
            "registration-v0.2.md",
            "方案_v2.md",
        )
        for fname in formal_names:
            rel = f"projects/demo/docs/{fname}"
            fpath = self.vault / "projects" / "demo" / "docs" / fname
            orig = f"# Formal {fname}\n".encode("utf-8")
            fpath.write_bytes(orig)

            p_pre, c_pre = run_safe_write(str(self.vault), rel, str(self.source_path), str(bak_dir), apply=False)
            self.assertEqual(c_pre, 1, fname)
            self.assertEqual(p_pre["reason"], "FORMAL_VERSION_TARGET_REJECTED", fname)
            self.assertEqual(p_pre["state"], "NOT_WRITTEN", fname)

            p_app, c_app = run_safe_write(
                str(self.vault), rel, str(self.source_path), str(bak_dir),
                expected_sha256=sha256_bytes(orig), expected_source_sha256=src_sha, apply=True,
            )
            self.assertEqual(c_app, 1, fname)
            self.assertEqual(p_app["reason"], "FORMAL_VERSION_TARGET_REJECTED", fname)
            self.assertEqual(p_app["state"], "NOT_WRITTEN", fname)
            self.assertEqual(fpath.read_bytes(), orig, fname)
        self.assertEqual(list(bak_dir.iterdir()), [])

        # Positive control: unversioned drafts still pass precheck and apply
        for dname in ("draft.md", "deadline-check-draft.md"):
            rel = f"projects/demo/{dname}"
            dpath = self.vault / "projects" / "demo" / dname
            orig = f"# Draft {dname}\n".encode("utf-8")
            dpath.write_bytes(orig)
            p_pre, c_pre = run_safe_write(str(self.vault), rel, str(self.source_path), str(bak_dir), apply=False)
            self.assertEqual(c_pre, 0, dname)
            self.assertEqual(p_pre["reason"], "PRECHECK_OK", dname)
            p_app, c_app = run_safe_write(
                str(self.vault), rel, str(self.source_path), str(bak_dir),
                expected_sha256=sha256_bytes(orig), expected_source_sha256=src_sha, apply=True,
            )
            self.assertEqual(c_app, 0, dname)
            self.assertEqual(p_app["state"], "WRITTEN_VERIFIED", dname)
            self.assertEqual(dpath.read_bytes(), self.source_bytes, dname)

    def test_p4a_fix4_exclusive_temp_conflict_preserves_existing_file(self) -> None:
        fixed_tmp = self.ext_dir / ".tmp-safe-fixed.part"
        preexisting = b"PREEXISTING_KEEP_INTACT"
        fixed_tmp.write_bytes(preexisting)
        target = self.ext_dir / "should-not-exist.md"

        class _FixedUUID:
            hex = "fixed"

        with mock.patch("ops.safe_io.uuid.uuid4", return_value=_FixedUUID()):
            ok, err = write_new_exclusive(target, b"new content")
        self.assertFalse(ok)
        self.assertEqual(err, "TEMP_FILE_CONFLICT")
        self.assertTrue(fixed_tmp.exists())
        self.assertEqual(fixed_tmp.read_bytes(), preexisting)
        self.assertFalse(target.exists())

        # Control: when our own exclusive temp file IS created and fsync fails, it IS cleaned up
        def _fail_excl(stage: str) -> None:
            if stage == "exclusive":
                raise OSError("injected exclusive fsync error")

        safe_io._fsync_hook = _fail_excl
        own_target = self.ext_dir / "own-fsync-fail.md"
        ok2, err2 = write_new_exclusive(own_target, b"new content", temp_prefix="own")
        self.assertFalse(ok2)
        self.assertEqual(err2, "STAGING_FSYNC_FAILED")
        self.assertFalse(own_target.exists())
        self.assertEqual([p.name for p in self.ext_dir.iterdir() if p.name.startswith(".tmp-own-")], [])

    def test_p4a_fix1_same_bytes_inode_swap_and_unverifiable_identity(self) -> None:
        orig_sha = sha256_bytes(self.original_bytes)
        src_sha = sha256_bytes(self.source_bytes)
        orig_read_bytes = Path.read_bytes

        # 1a: Same-path, same-bytes third-party replacement (different st_ino) during rollback fsync
        replaced = {"done": False}
        failed_once = {"done": False}
        swap_info: dict[str, int] = {}

        def _fail_first_post_read(self_p: Path) -> bytes:
            if replaced["done"] and not failed_once["done"] and self_p == self.target_path:
                failed_once["done"] = True
                raise OSError("transient post-replace read error")
            return orig_read_bytes(self_p)

        def _swap_same_bytes_during_rollback(stage: str) -> None:
            if stage == "rollback":
                swap_info["before"] = os.lstat(self.target_path).st_ino
                alt = self.target_path.parent / "third-party-same-bytes.md"
                alt.write_bytes(self.source_bytes)
                os.replace(alt, self.target_path)
                swap_info["after"] = os.lstat(self.target_path).st_ino

        safe_io._after_replace_before_readback_hook = lambda: replaced.__setitem__("done", True)
        safe_io._fsync_hook = _swap_same_bytes_during_rollback
        with mock.patch.object(Path, "read_bytes", _fail_first_post_read):
            p_sw, c_sw = run_safe_write(
                str(self.vault), self.target_rel, str(self.source_path), str(self.backup_dir),
                expected_sha256=orig_sha, expected_source_sha256=src_sha, apply=True,
            )
        self.assertIn("before", swap_info)
        self.assertIn("after", swap_info)
        self.assertNotEqual(swap_info["before"], swap_info["after"])
        self.assertEqual(c_sw, 1)
        self.assertEqual(p_sw["reason"], "THIRD_PARTY_MODIFIED_CONFLICT")
        self.assertEqual(p_sw["state"], "CONFLICT_PRESERVED")
        self.assertEqual(os.lstat(self.target_path).st_ino, swap_info["after"])
        self.assertEqual(self.target_path.read_bytes(), self.source_bytes)
        self.assertEqual((self.backup_dir / str(p_sw["backup_name"])).read_bytes(), self.original_bytes)
        self.assertEqual([p.name for p in self.target_path.parent.iterdir() if p.name.startswith(".tmp-")], [])

        # 1b: Unverifiable file identity (e.g. st_ino == 0) must NOT roll back
        self.target_path.write_bytes(self.original_bytes)
        replaced["done"] = False
        failed_once["done"] = False
        safe_io._fsync_hook = None
        safe_io._after_replace_before_readback_hook = lambda: replaced.__setitem__("done", True)
        with mock.patch.object(Path, "read_bytes", _fail_first_post_read), mock.patch.object(
            safe_io, "_file_identity", return_value=None
        ):
            p_unv, c_unv = run_safe_write(
                str(self.vault), self.target_rel, str(self.source_path), str(self.backup_dir),
                expected_sha256=orig_sha, expected_source_sha256=src_sha, apply=True,
            )
        self.assertEqual(c_unv, 1)
        self.assertEqual(p_unv["reason"], "POST_WRITE_UNVERIFIED_MANUAL_REQUIRED")
        self.assertEqual(p_unv["state"], "WRITTEN_UNVERIFIED")
        self.assertEqual(self.target_path.read_bytes(), self.source_bytes)
        self.assertEqual((self.backup_dir / str(p_unv["backup_name"])).read_bytes(), self.original_bytes)
        self.assertEqual([p.name for p in self.target_path.parent.iterdir() if p.name.startswith(".tmp-")], [])

        # 1c: Identity becomes unavailable right before rollback os.replace -> ROLLBACK_FAILED_MANUAL_REQUIRED
        self.target_path.write_bytes(self.original_bytes)
        replaced["done"] = False
        failed_once["done"] = False
        orig_file_id = safe_io._file_identity
        drop_id = {"active": False}

        def _drop_during_rollback(stage: str) -> None:
            if stage == "rollback":
                drop_id["active"] = True

        def _maybe_none_id(st: os.stat_result) -> tuple[int, int] | None:
            if drop_id["active"]:
                return None
            return orig_file_id(st)

        safe_io._fsync_hook = _drop_during_rollback
        safe_io._after_replace_before_readback_hook = lambda: replaced.__setitem__("done", True)
        with mock.patch.object(Path, "read_bytes", _fail_first_post_read), mock.patch.object(
            safe_io, "_file_identity", _maybe_none_id
        ):
            p_rb_unv, c_rb_unv = run_safe_write(
                str(self.vault), self.target_rel, str(self.source_path), str(self.backup_dir),
                expected_sha256=orig_sha, expected_source_sha256=src_sha, apply=True,
            )
        self.assertEqual(c_rb_unv, 1)
        self.assertEqual(p_rb_unv["reason"], "ROLLBACK_FAILED_MANUAL_REQUIRED")
        self.assertEqual(p_rb_unv["state"], "WRITTEN_UNVERIFIED")
        self.assertEqual(self.target_path.read_bytes(), self.source_bytes)
        self.assertEqual((self.backup_dir / str(p_rb_unv["backup_name"])).read_bytes(), self.original_bytes)
        self.assertEqual([p.name for p in self.target_path.parent.iterdir() if p.name.startswith(".tmp-")], [])

    def test_p4a_fix1_first_verify_unverifiable_identity_never_reports_verified(self) -> None:
        orig_sha = sha256_bytes(self.original_bytes)
        src_sha = sha256_bytes(self.source_bytes)

        # Case 1: _file_identity always None, real byte reads succeed -> WRITTEN_UNVERIFIED (no rollback)
        with mock.patch.object(safe_io, "_file_identity", return_value=None):
            p1, c1 = run_safe_write(
                str(self.vault), self.target_rel, str(self.source_path), str(self.backup_dir),
                expected_sha256=orig_sha, expected_source_sha256=src_sha, apply=True,
            )
        self.assertEqual(c1, 1)
        self.assertEqual(p1["reason"], "POST_WRITE_UNVERIFIED_MANUAL_REQUIRED")
        self.assertEqual(p1["state"], "WRITTEN_UNVERIFIED")
        self.assertEqual(self.target_path.read_bytes(), self.source_bytes)
        self.assertEqual((self.backup_dir / str(p1["backup_name"])).read_bytes(), self.original_bytes)
        self.assertEqual([p.name for p in self.target_path.parent.iterdir() if p.name.startswith(".tmp-")], [])

        # Case 2: staging identity valid, post-replace identity None, real byte reads succeed -> WRITTEN_UNVERIFIED
        self.target_path.write_bytes(self.original_bytes)
        orig_file_id = safe_io._file_identity
        after_replace = {"active": False}

        def _drop_after_replace(st: os.stat_result) -> tuple[int, int] | None:
            if after_replace["active"]:
                return None
            return orig_file_id(st)

        safe_io._after_replace_before_readback_hook = lambda: after_replace.__setitem__("active", True)
        with mock.patch.object(safe_io, "_file_identity", _drop_after_replace):
            p2, c2 = run_safe_write(
                str(self.vault), self.target_rel, str(self.source_path), str(self.backup_dir),
                expected_sha256=orig_sha, expected_source_sha256=src_sha, apply=True,
            )
        self.assertEqual(c2, 1)
        self.assertEqual(p2["reason"], "POST_WRITE_UNVERIFIED_MANUAL_REQUIRED")
        self.assertEqual(p2["state"], "WRITTEN_UNVERIFIED")
        self.assertEqual(self.target_path.read_bytes(), self.source_bytes)
        self.assertEqual((self.backup_dir / str(p2["backup_name"])).read_bytes(), self.original_bytes)
        self.assertEqual([p.name for p in self.target_path.parent.iterdir() if p.name.startswith(".tmp-")], [])

        # Control: valid identity and matching bytes -> APPLIED / WRITTEN_VERIFIED
        self.target_path.write_bytes(self.original_bytes)
        safe_io._after_replace_before_readback_hook = None
        p_ok, c_ok = run_safe_write(
            str(self.vault), self.target_rel, str(self.source_path), str(self.backup_dir),
            expected_sha256=orig_sha, expected_source_sha256=src_sha, apply=True,
        )
        self.assertEqual(c_ok, 0)
        self.assertEqual(p_ok["reason"], "APPLIED")
        self.assertEqual(p_ok["state"], "WRITTEN_VERIFIED")
        self.assertEqual(self.target_path.read_bytes(), self.source_bytes)
        self.assertEqual((self.backup_dir / str(p_ok["backup_name"])).read_bytes(), self.original_bytes)
        self.assertEqual([p.name for p in self.target_path.parent.iterdir() if p.name.startswith(".tmp-")], [])


if __name__ == "__main__":
    unittest.main()
