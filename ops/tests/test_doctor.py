"""Unit and counterexample tests for `ops doctor` (Codex counterexample A)."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import subprocess
import sys
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
OPS_DIR = REPO_ROOT / "ops"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ops import FAIL, NOT_CONFIGURED, PASS, UNKNOWN, WARN, aggregate_status  # noqa: E402
from ops.doctor import run_doctor  # noqa: E402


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


def _snapshot_tree(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            result[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return result


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "ops", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _check_by_id(payload: dict, check_id: str) -> dict:
    for item in payload["checks"]:
        if item["id"] == check_id:
            return item
    raise AssertionError(f"missing check id: {check_id}")


class DoctorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = _make_work_root()
        self.addCleanup(_cleanup_work_root, self.work)
        self.vault = self.work / "vault"
        shutil.copytree(REPO_ROOT / "vault", self.vault)
        self.canary_name = "outside-canary-demo.md"
        self.canary_text = "CANARY_OUTSIDE_MARKER_999"
        self.canary = self.work / self.canary_name
        self.canary.write_text(self.canary_text, encoding="utf-8")

    def _assert_no_leak(self, text: str) -> None:
        self.assertNotIn(self.canary_text, text)
        self.assertNotIn(self.canary_name, text)
        self.assertNotIn(str(self.vault), text)
        self.assertNotIn("registration-v0.2.md", text)
        self.assertNotIn("社区活动报名项目", text)

    def test_sample_vault_passes_without_snapshot_and_writes_nothing(self) -> None:
        before = _snapshot_tree(self.vault)
        proc = _run_cli("doctor", "--root", str(self.vault))
        after = _snapshot_tree(self.vault)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(before, after)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["schema"], 1)
        self.assertEqual(payload["status"], PASS)
        self.assertEqual([c["id"] for c in payload["checks"]], sorted(c["id"] for c in payload["checks"]))
        self.assertEqual(_check_by_id(payload, "core.entries")["status"], PASS)
        self.assertEqual(_check_by_id(payload, "projects.index")["status"], PASS)
        self.assertEqual(_check_by_id(payload, "projects.links")["status"], PASS)
        self.assertEqual(_check_by_id(payload, "projects.brief")["status"], PASS)
        self.assertEqual(_check_by_id(payload, "snapshot.report")["status"], NOT_CONFIGURED)
        self._assert_no_leak(proc.stdout + proc.stderr)

    def test_snapshot_report_states_and_incomplete_args(self) -> None:
        report = self.work / "report.json"
        report.write_text(
            json.dumps([{"source": {"path": "demo"}, "endTime": "2026-01-01T00:00:00Z", "stats": {"errorCount": 0}}]),
            encoding="utf-8",
        )
        # Recent -> PASS (0)
        proc = _run_cli(
            "doctor", "--root", str(self.vault),
            "--snapshot-report", str(report), "--source", "demo",
            "--snapshot-days", "7", "--now", "2026-01-05T00:00:00Z",
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(_check_by_id(json.loads(proc.stdout), "snapshot.report")["reason"], "RECENT_REPORT")

        # Stale -> WARN (0)
        proc = _run_cli(
            "doctor", "--root", str(self.vault),
            "--snapshot-report", str(report), "--source", "demo",
            "--snapshot-days", "3", "--now", "2026-01-10T00:00:00Z",
        )
        self.assertEqual(proc.returncode, 0)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], WARN)
        self.assertEqual(_check_by_id(payload, "snapshot.report")["reason"], "STALE")

        # Missing source -> FAIL (1)
        proc = _run_cli(
            "doctor", "--root", str(self.vault),
            "--snapshot-report", str(report), "--source", "other",
            "--snapshot-days", "7", "--now", "2026-01-05T00:00:00Z",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(_check_by_id(json.loads(proc.stdout), "snapshot.report")["reason"], "NO_SNAPSHOT")

        # Snapshot error -> FAIL (1)
        report.write_text(
            json.dumps([{"source": {"path": "demo"}, "endTime": "2026-01-01T00:00:00Z", "stats": {"errorCount": 2}}]),
            encoding="utf-8",
        )
        proc = _run_cli(
            "doctor", "--root", str(self.vault),
            "--snapshot-report", str(report), "--source", "demo",
            "--snapshot-days", "7", "--now", "2026-01-05T00:00:00Z",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(_check_by_id(json.loads(proc.stdout), "snapshot.report")["reason"], "SNAPSHOT_ERRORS")

        # Incomplete snapshot args -> exit 2
        proc = _run_cli("doctor", "--root", str(self.vault), "--snapshot-report", str(report))
        self.assertEqual(proc.returncode, 2)
        proc = _run_cli("doctor", "--root", str(self.vault), "--snapshot-days", "-1")
        self.assertEqual(proc.returncode, 2)

    def test_broken_link_not_masked_by_recent_snapshot(self) -> None:
        readme = self.vault / "projects" / "community" / "README.md"
        readme.write_text(readme.read_text(encoding="utf-8") + "\n- [bad](docs/nonexistent.md)\n", encoding="utf-8")
        report = self.work / "report.json"
        report.write_text(
            json.dumps([{"source": {"path": "demo"}, "endTime": "2026-01-01T00:00:00Z", "stats": {"errorCount": 0}}]),
            encoding="utf-8",
        )
        before = _snapshot_tree(self.vault)
        proc = _run_cli(
            "doctor", "--root", str(self.vault),
            "--snapshot-report", str(report), "--source", "demo",
            "--snapshot-days", "7", "--now", "2026-01-05T00:00:00Z",
        )
        after = _snapshot_tree(self.vault)
        self.assertEqual(before, after)
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], FAIL)
        self.assertEqual(_check_by_id(payload, "snapshot.report")["status"], PASS)
        self.assertEqual(_check_by_id(payload, "projects.links")["status"], FAIL)
        self.assertEqual(_check_by_id(payload, "projects.links")["reason"], "BROKEN_LINK")
        self._assert_no_leak(proc.stdout + proc.stderr)

    def test_parent_traversal_link_rejected_without_leaking_sentinel(self) -> None:
        readme = self.vault / "projects" / "community" / "README.md"
        readme.write_text(
            readme.read_text(encoding="utf-8") + f"\n- [escape](../../../{self.canary_name})\n",
            encoding="utf-8",
        )
        proc = _run_cli("doctor", "--root", str(self.vault))
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], FAIL)
        self.assertEqual(_check_by_id(payload, "projects.links")["reason"], "PATH_ESCAPE")
        self._assert_no_leak(proc.stdout + proc.stderr)

    def test_symlink_and_windows_junction_rejected(self) -> None:
        # Mocked symlink/junction check (cross-platform)
        target_file = self.vault / "AGENTS.md"
        orig_is_symlink = Path.is_symlink

        def fake_symlink(self_path: Path) -> bool:
            if self_path.resolve(strict=False) == target_file.resolve(strict=False):
                return True
            return orig_is_symlink(self_path)

        with mock.patch.object(Path, "is_symlink", autospec=True, side_effect=fake_symlink):
            payload, code = run_doctor(str(self.vault))
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], FAIL)
        self.assertEqual(_check_by_id(payload, "core.entries")["reason"], "UNSAFE_LINK_DETECTED")

        # Real Windows junction check when running on Windows
        if os.name == "nt":
            outside_dir = self.work / "outside-junc-dir"
            outside_dir.mkdir()
            (outside_dir / "leak.md").write_text(self.canary_text, encoding="utf-8")
            junc_path = self.vault / "projects" / "community" / "junc-target"
            mk = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junc_path), str(outside_dir)],
                capture_output=True,
                text=True,
            )
            if mk.returncode == 0:
                try:
                    readme = self.vault / "projects" / "community" / "README.md"
                    readme.write_text(readme.read_text(encoding="utf-8") + "\n- [j](junc-target/leak.md)\n", encoding="utf-8")
                    proc = _run_cli("doctor", "--root", str(self.vault))
                    self.assertEqual(proc.returncode, 1)
                    payload = json.loads(proc.stdout)
                    self.assertEqual(_check_by_id(payload, "projects.links")["reason"], "UNSAFE_LINK_DETECTED")
                    self._assert_no_leak(proc.stdout + proc.stderr)
                finally:
                    subprocess.run(["cmd", "/c", "rmdir", str(junc_path)], capture_output=True)

    def test_unreadable_entry_returns_unknown_and_nonzero(self) -> None:
        policy_path = self.vault / "AI-POLICY.md"
        orig_read_bytes = Path.read_bytes

        def fake_read(self_path: Path) -> bytes:
            if self_path.resolve(strict=False) == policy_path.resolve(strict=False):
                raise PermissionError("denied")
            return orig_read_bytes(self_path)

        with mock.patch.object(Path, "read_bytes", autospec=True, side_effect=fake_read):
            payload, code = run_doctor(str(self.vault))
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], UNKNOWN)
        self.assertEqual(_check_by_id(payload, "core.entries")["status"], UNKNOWN)
        self.assertEqual(_check_by_id(payload, "core.entries")["reason"], "UNREADABLE_FILE")

    def test_duplicate_or_empty_brief_markers_fail(self) -> None:
        current = self.vault / "projects" / "community" / "CURRENT.md"
        original = current.read_text(encoding="utf-8")
        for bad in (
            original + "\n<!-- current-brief:start -->\n<!-- current-brief:end -->\n",
            original.replace("<!-- current-brief:end -->", ""),
            "<!-- current-brief:start -->\n   \n<!-- current-brief:end -->\n",
        ):
            with self.subTest(bad_len=len(bad)):
                current.write_text(bad, encoding="utf-8")
                payload, code = run_doctor(str(self.vault))
                self.assertEqual(code, 1)
                self.assertEqual(_check_by_id(payload, "projects.brief")["status"], FAIL)
                self.assertEqual(_check_by_id(payload, "projects.brief")["reason"], "INVALID_CURRENT_MARKERS")

    def test_long_current_warns_without_failing(self) -> None:
        current = self.vault / "projects" / "community" / "CURRENT.md"
        extra_lines = "\n".join(f"- line {i}" for i in range(160))
        current.write_text(current.read_text(encoding="utf-8") + "\n" + extra_lines + "\n", encoding="utf-8")
        payload, code = run_doctor(str(self.vault))
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], WARN)
        self.assertEqual(_check_by_id(payload, "projects.brief")["reason"], "LONG_CURRENT")

    def test_all_not_configured_never_passes(self) -> None:
        self.assertEqual(aggregate_status([{"status": NOT_CONFIGURED}]), UNKNOWN)

    def test_static_no_network_or_home_probes(self) -> None:
        forbidden_imports = {"http", "urllib", "socket", "requests", "subprocess", "tkinter", "ctypes"}
        forbidden_tokens = ("Path.home", "expanduser", "USERPROFILE", "LOCALAPPDATA", "APPDATA")
        for py in OPS_DIR.glob("*.py"):
            source = py.read_text(encoding="utf-8")
            for token in forbidden_tokens:
                self.assertNotIn(token, source, f"{token} found in {py.name}")
            tree = ast.parse(source, filename=py.name)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if py.name == "__init__.py" and top == "urllib":
                            continue
                        self.assertNotIn(top, forbidden_imports, f"{top} imported in {py.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    if top == "urllib" and node.module == "urllib.parse":
                        continue
                    self.assertNotIn(top, forbidden_imports, f"{top} imported in {py.name}")


if __name__ == "__main__":
    unittest.main()
