"""Unit and counterexample tests for `ops verify-restore` (Codex counterexample B & V1.0-02 fixes)."""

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

from ops import FAIL, PASS, UNKNOWN  # noqa: E402
from ops.restore import run_verify_restore  # noqa: E402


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


class RestoreVerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = _make_work_root()
        self.addCleanup(_cleanup_work_root, self.work)
        self.src = self.work / "source"
        self.dst = self.work / "restored"
        self.src.mkdir()
        (self.src / "sub").mkdir()
        (self.src / "alpha.txt").write_bytes(b"hello-alpha\n")
        (self.src / "sub" / "beta.bin").write_bytes(b"\x00\x01\x02\x03")
        shutil.copytree(self.src, self.dst)

    def _assert_no_leak(self, text: str) -> None:
        self.assertNotIn("alpha.txt", text)
        self.assertNotIn("beta.bin", text)
        self.assertNotIn(str(self.src), text)
        self.assertNotIn(str(self.dst), text)

    def test_identical_independent_copy_passes(self) -> None:
        proc = _run_cli("verify-restore", "--source", str(self.src), "--restored", str(self.dst))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], PASS)
        self.assertEqual(payload["reason"], "OK")
        self.assertEqual(
            payload["counts"],
            {"total": 2, "matched": 2, "missing": 0, "extra": 0, "different": 0, "unreadable": 0},
        )
        self._assert_no_leak(proc.stdout + proc.stderr)

    def test_missing_extra_and_single_byte_diff_fail(self) -> None:
        (self.dst / "alpha.txt").unlink()
        payload, code = run_verify_restore(str(self.src), str(self.dst))
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], FAIL)
        self.assertEqual(payload["counts"]["missing"], 1)

        shutil.rmtree(self.dst)
        shutil.copytree(self.src, self.dst)
        (self.dst / "extra.txt").write_bytes(b"unexpected")
        payload, code = run_verify_restore(str(self.src), str(self.dst))
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], FAIL)
        self.assertEqual(payload["counts"]["extra"], 1)

        shutil.rmtree(self.dst)
        shutil.copytree(self.src, self.dst)
        (self.dst / "sub" / "beta.bin").write_bytes(b"\x00\x01\x02\x04")
        payload, code = run_verify_restore(str(self.src), str(self.dst))
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], FAIL)
        self.assertEqual(payload["counts"]["different"], 1)

    def test_unreadable_file_returns_unknown_and_nonzero(self) -> None:
        target = self.dst / "alpha.txt"
        orig_open = Path.open

        def fake_open(self_path: Path, *args, **kwargs):
            if self_path.resolve(strict=False) == target.resolve(strict=False):
                raise PermissionError("denied")
            return orig_open(self_path, *args, **kwargs)

        with mock.patch.object(Path, "open", autospec=True, side_effect=fake_open):
            payload, code = run_verify_restore(str(self.src), str(self.dst))
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], UNKNOWN)
        self.assertEqual(payload["reason"], "UNREADABLE_FILES")
        self.assertEqual(payload["counts"]["unreadable"], 1)

    def test_same_nested_empty_and_link_directories_rejected(self) -> None:
        payload, code = run_verify_restore(str(self.src), str(self.src))
        self.assertEqual(code, 1)
        self.assertEqual(payload["reason"], "SAME_DIRECTORY")

        nested = self.src / "nested-copy"
        shutil.copytree(self.src, nested, ignore=shutil.ignore_patterns("nested-copy"))
        payload, code = run_verify_restore(str(self.src), str(nested))
        self.assertEqual(code, 1)
        self.assertEqual(payload["reason"], "NESTED_DIRECTORY")
        payload, code = run_verify_restore(str(nested), str(self.src))
        self.assertEqual(code, 1)
        self.assertEqual(payload["reason"], "NESTED_DIRECTORY")

        empty_a = self.work / "empty-a"
        empty_b = self.work / "empty-b"
        empty_a.mkdir()
        empty_b.mkdir()
        payload, code = run_verify_restore(str(empty_a), str(self.dst))
        self.assertEqual(code, 1)
        self.assertEqual(payload["reason"], "EMPTY_SAMPLE")
        payload, code = run_verify_restore(str(self.src), str(empty_b))
        self.assertEqual(code, 1)
        self.assertEqual(payload["reason"], "EMPTY_SAMPLE")

        bad_file = self.dst / "alpha.txt"
        orig_is_symlink = Path.is_symlink

        def fake_symlink(self_path: Path) -> bool:
            if self_path.resolve(strict=False) == bad_file.resolve(strict=False):
                return True
            return orig_is_symlink(self_path)

        with mock.patch.object(Path, "is_symlink", autospec=True, side_effect=fake_symlink):
            payload, code = run_verify_restore(str(self.src), str(self.dst))
        self.assertEqual(code, 1)
        self.assertEqual(payload["reason"], "UNSAFE_LINK_DETECTED")

    def test_unc_network_paths_rejected_before_io(self) -> None:
        unc_variants = (
            r"\\192.0.2.1\share\dir",
            "//192.0.2.1/share/dir",
            "/\\example.invalid/share/dir",
            "\\/example.invalid/share/dir",
        )
        for bad in unc_variants:
            with self.subTest(role="source", path=bad):
                with mock.patch("os.lstat", side_effect=AssertionError("lstat must not be called for UNC")) as m_lstat:
                    payload, code = run_verify_restore(bad, str(self.dst))
                    self.assertEqual(code, 1)
                    self.assertEqual(payload["reason"], "UNC_PATH_REJECTED")
                    self.assertEqual(m_lstat.call_count, 0)

            with self.subTest(role="restored", path=bad):
                with mock.patch("os.lstat", side_effect=AssertionError("lstat must not be called for UNC")) as m_lstat:
                    payload, code = run_verify_restore(str(self.src), bad)
                    self.assertEqual(code, 1)
                    self.assertEqual(payload["reason"], "UNC_PATH_REJECTED")
                    self.assertEqual(m_lstat.call_count, 0)

    def test_windows_single_slash_and_drive_relative_rejected_vs_normal_relative(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows root-relative/drive-relative path forms only apply on Windows")

        # Control: normal relative paths pass.
        rel_src = os.path.relpath(self.src, REPO_ROOT)
        rel_dst = os.path.relpath(self.dst, REPO_ROOT)
        rel_proc = _run_cli("verify-restore", "--source", rel_src, "--restored", rel_dst)
        self.assertEqual(rel_proc.returncode, 0, rel_proc.stderr)
        self.assertEqual(json.loads(rel_proc.stdout)["status"], PASS)

        bad_forms = (r"\vault", "/vault", "C:vault")
        for bad in bad_forms:
            with self.subTest(role="source", path=bad):
                with mock.patch("os.lstat", side_effect=AssertionError("lstat must not be called for unsupported form")) as m_lstat:
                    payload, code = run_verify_restore(bad, str(self.dst))
                    self.assertEqual(code, 1)
                    self.assertEqual(payload["reason"], "UNSUPPORTED_PATH_FORM")
                    self.assertEqual(m_lstat.call_count, 0)

            with self.subTest(role="restored", path=bad):
                with mock.patch("os.lstat", side_effect=AssertionError("lstat must not be called for unsupported form")) as m_lstat:
                    payload, code = run_verify_restore(str(self.src), bad)
                    self.assertEqual(code, 1)
                    self.assertEqual(payload["reason"], "UNSUPPORTED_PATH_FORM")
                    self.assertEqual(m_lstat.call_count, 0)

    def test_windows_real_junction_entries_and_tree_rejected(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows junction test requires Windows")

        real_parent = self.work / "real-parent"
        sub_src = real_parent / "sub-src"
        sub_dst = real_parent / "sub-dst"
        shutil.copytree(self.src, sub_src)
        shutil.copytree(self.dst, sub_dst)

        junc_parent = self.work / "junc-parent"
        junc_child = self.dst / "junc-sub"
        created: list[Path] = []
        try:
            for link_path, target in ((junc_parent, real_parent), (junc_child, sub_src)):
                mk = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(link_path), str(target)],
                    capture_output=True,
                    text=True,
                )
                if mk.returncode != 0:
                    self.skipTest(f"mklink /J unavailable: {mk.returncode}")
                created.append(link_path)

            # 1) Intermediate junction in --source
            payload, code = run_verify_restore(str(junc_parent / "sub-src"), str(self.dst))
            self.assertEqual(code, 1)
            self.assertEqual(payload["reason"], "UNSAFE_LINK_DETECTED")

            # 2) Intermediate junction in --restored
            payload, code = run_verify_restore(str(self.src), str(junc_parent / "sub-dst"))
            self.assertEqual(code, 1)
            self.assertEqual(payload["reason"], "UNSAFE_LINK_DETECTED")

            # 3) Real junction directory inside restored tree
            payload, code = run_verify_restore(str(self.src), str(self.dst))
            self.assertEqual(code, 1)
            self.assertEqual(payload["reason"], "UNSAFE_LINK_DETECTED")
        finally:
            for link_path in created:
                subprocess.run(["cmd", "/c", "rmdir", str(link_path)], capture_output=True)
                self.assertFalse(link_path.exists())


if __name__ == "__main__":
    unittest.main()
