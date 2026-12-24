"""Unit and counterexample tests for `ops verify-restore` (Codex counterexample B)."""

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
        # Missing one file
        (self.dst / "alpha.txt").unlink()
        payload, code = run_verify_restore(str(self.src), str(self.dst))
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], FAIL)
        self.assertEqual(payload["counts"]["missing"], 1)

        # Extra file
        shutil.rmtree(self.dst)
        shutil.copytree(self.src, self.dst)
        (self.dst / "extra.txt").write_bytes(b"unexpected")
        payload, code = run_verify_restore(str(self.src), str(self.dst))
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], FAIL)
        self.assertEqual(payload["counts"]["extra"], 1)

        # Single-byte modification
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
        # Same directory
        payload, code = run_verify_restore(str(self.src), str(self.src))
        self.assertEqual(code, 1)
        self.assertEqual(payload["reason"], "SAME_DIRECTORY")

        # Nested child directory
        nested = self.src / "nested-copy"
        shutil.copytree(self.src, nested, ignore=shutil.ignore_patterns("nested-copy"))
        payload, code = run_verify_restore(str(self.src), str(nested))
        self.assertEqual(code, 1)
        self.assertEqual(payload["reason"], "NESTED_DIRECTORY")
        payload, code = run_verify_restore(str(nested), str(self.src))
        self.assertEqual(code, 1)
        self.assertEqual(payload["reason"], "NESTED_DIRECTORY")

        # Empty source / restored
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

        # Mocked symlink inside restored tree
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


if __name__ == "__main__":
    unittest.main()
