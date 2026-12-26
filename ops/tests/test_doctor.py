"""Unit and counterexample tests for `ops doctor` (Codex counterexample A & V1.0-02 fixes)."""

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


def _assert_static_offline_imports(source: str, filename: str) -> None:
    forbidden_imports = {"http", "urllib", "socket", "requests", "subprocess", "tkinter", "ctypes"}
    forbidden_tokens = ("Path.home", "expanduser", "USERPROFILE", "LOCALAPPDATA", "APPDATA")
    for token in forbidden_tokens:
        if token in source:
            raise AssertionError(f"{token} found in {filename}")
    if filename == "locks.py":
        for bad_win in ("TerminateProcess", "OpenProcess", "ShellExecute", "CreateProcess", "WinExec"):
            if bad_win in source:
                raise AssertionError(f"{bad_win} found in {filename}")
    tree = ast.parse(source, filename=filename)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top == "ctypes" and filename == "locks.py":
                    continue
                if top in forbidden_imports:
                    raise AssertionError(f"{top} imported in {filename}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            if node.module == "urllib.parse" and all(a.name == "unquote" and a.asname is None for a in node.names):
                continue
            if top == "ctypes" and filename == "locks.py":
                continue
            if top in forbidden_imports:
                raise AssertionError(f"{node.module} imported in {filename}")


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
        links = _check_by_id(payload, "projects.links")
        self.assertEqual(links["status"], PASS)
        self.assertEqual(links["counts"]["unverified_package_refs"], 3)
        self.assertEqual(_check_by_id(payload, "projects.brief")["status"], PASS)
        self.assertEqual(_check_by_id(payload, "snapshot.report")["status"], NOT_CONFIGURED)
        self._assert_no_leak(proc.stdout + proc.stderr)

    def test_snapshot_report_states_and_incomplete_args(self) -> None:
        report = self.work / "report.json"
        report.write_text(
            json.dumps([{"source": {"path": "demo"}, "endTime": "2026-01-01T00:00:00Z", "stats": {"errorCount": 0}}]),
            encoding="utf-8",
        )
        proc = _run_cli(
            "doctor", "--root", str(self.vault),
            "--snapshot-report", str(report), "--source", "demo",
            "--snapshot-days", "7", "--now", "2026-01-05T00:00:00Z",
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(_check_by_id(json.loads(proc.stdout), "snapshot.report")["reason"], "RECENT_REPORT")

        proc = _run_cli(
            "doctor", "--root", str(self.vault),
            "--snapshot-report", str(report), "--source", "demo",
            "--snapshot-days", "3", "--now", "2026-01-10T00:00:00Z",
        )
        self.assertEqual(proc.returncode, 0)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], WARN)
        self.assertEqual(_check_by_id(payload, "snapshot.report")["reason"], "STALE")

        proc = _run_cli(
            "doctor", "--root", str(self.vault),
            "--snapshot-report", str(report), "--source", "other",
            "--snapshot-days", "7", "--now", "2026-01-05T00:00:00Z",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(_check_by_id(json.loads(proc.stdout), "snapshot.report")["reason"], "NO_SNAPSHOT")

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

        proc = _run_cli("doctor", "--root", str(self.vault), "--snapshot-report", str(report))
        self.assertEqual(proc.returncode, 2)
        proc = _run_cli("doctor", "--root", str(self.vault), "--snapshot-days", "-1")
        self.assertEqual(proc.returncode, 2)

    def test_cli_arg_errors_do_not_echo_raw_inputs(self) -> None:
        bad_cases = (
            ("doctor", "--root", str(self.vault), "--snapshot-days", "CANARY_BAD_INT_999"),
            ("doctor", "--root", str(self.vault), "--unknown-opt", "CANARY_OPT_999"),
            ("doctor", "--root", str(self.vault), "extra canary path"),
            ("doctor", "--root", str(self.vault), "--now", "CANARY_BAD_TIME_999"),
            ("verify-restore", "--source", str(self.vault), "--extra-flag", "CANARY_RES_999"),
        )
        for args in bad_cases:
            with self.subTest(args=args):
                proc = _run_cli(*args)
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(proc.stdout, "")
                err_payload = json.loads(proc.stderr)
                self.assertEqual(err_payload["status"], FAIL)
                self.assertEqual(err_payload["reason"], "INVALID_ARGUMENTS")
                combined = proc.stdout + proc.stderr
                for marker in ("CANARY_BAD_INT_999", "CANARY_OPT_999", "extra canary path", "CANARY_BAD_TIME_999", "CANARY_RES_999", "Traceback", str(self.vault)):
                    self.assertNotIn(marker, combined)

    def test_split_project_missing_decisions_fails_even_without_link(self) -> None:
        proj_dir = self.vault / "projects" / "nolink-split"
        proj_dir.mkdir()
        (proj_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
        (proj_dir / "CURRENT.md").write_text(
            "<!-- current-brief:start -->\n- status: ok\n<!-- current-brief:end -->\n",
            encoding="utf-8",
        )
        index = self.vault / "AI-INDEX.md"
        index.write_text(
            index.read_text(encoding="utf-8") + "\n- [nolink](projects/nolink-split/README.md)\n",
            encoding="utf-8",
        )
        payload, code = run_doctor(str(self.vault))
        self.assertEqual(code, 1)
        idx_check = _check_by_id(payload, "projects.index")
        self.assertEqual(idx_check["status"], FAIL)
        self.assertEqual(idx_check["reason"], "PROJECT_ENTRY_MISSING")
        self.assertEqual(idx_check["counts"]["missing"], 1)

    def test_package_sibling_allowlist_rejects_unknown_and_encoded_refs(self) -> None:
        index = self.vault / "AI-INDEX.md"
        base_text = index.read_text(encoding="utf-8")
        bad_refs = (
            "../docs/NOT_REAL_02.md",
            "%2e%2e/docs/workflow.md",
            "../docs/%77orkflow.md",
            "../skills/fake/SKILL.md",
        )
        for bad in bad_refs:
            with self.subTest(bad=bad):
                index.write_text(base_text + f"\n- [x]({bad})\n", encoding="utf-8")
                payload, code = run_doctor(str(self.vault))
                self.assertEqual(code, 1)
                self.assertEqual(_check_by_id(payload, "projects.links")["status"], FAIL)
                self.assertEqual(_check_by_id(payload, "projects.links")["reason"], "PATH_ESCAPE")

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

    def test_parent_traversal_link_rejected_without_leaking_canary(self) -> None:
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

    def test_mocked_symlink_rejected(self) -> None:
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

    def test_windows_real_junction_root_snapshot_and_link_rejected(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows junction test requires Windows")

        target_parent = self.work / "outside-target"
        sub_vault = target_parent / "normal-vault"
        shutil.copytree(REPO_ROOT / "vault", sub_vault)
        report_file = target_parent / "report.json"
        report_file.write_text(
            json.dumps([{"source": {"path": "demo"}, "endTime": "2026-01-01T00:00:00Z", "stats": {"errorCount": 0}}]),
            encoding="utf-8",
        )
        (target_parent / "leak.md").write_text(self.canary_text, encoding="utf-8")

        junc_entry = self.work / "junc-entry"
        junc_inside = self.vault / "projects" / "community" / "junc-target"
        created: list[Path] = []
        try:
            for link_path, real_target in ((junc_entry, target_parent), (junc_inside, target_parent)):
                mk = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(link_path), str(real_target)],
                    capture_output=True,
                    text=True,
                )
                if mk.returncode != 0:
                    self.skipTest(f"mklink /J unavailable: {mk.returncode}")
                created.append(link_path)

            # 1) Intermediate junction in --root (<junction>/normal-vault)
            proc = _run_cli("doctor", "--root", str(junc_entry / "normal-vault"))
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], FAIL)
            self.assertEqual(_check_by_id(payload, "core.entries")["reason"], "UNSAFE_LINK_DETECTED")
            self._assert_no_leak(proc.stdout + proc.stderr)

            # 2) Intermediate junction in --snapshot-report (<junction>/report.json)
            proc = _run_cli(
                "doctor", "--root", str(self.vault),
                "--snapshot-report", str(junc_entry / "report.json"),
                "--source", "demo", "--snapshot-days", "7", "--now", "2026-01-05T00:00:00Z",
            )
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], FAIL)
            self.assertEqual(_check_by_id(payload, "snapshot.report")["reason"], "UNSAFE_LINK_DETECTED")
            self._assert_no_leak(proc.stdout + proc.stderr)

            # 3) Vault Markdown link pointing through a real junction
            readme = self.vault / "projects" / "community" / "README.md"
            readme.write_text(readme.read_text(encoding="utf-8") + "\n- [j](junc-target/leak.md)\n", encoding="utf-8")
            proc = _run_cli("doctor", "--root", str(self.vault))
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertEqual(_check_by_id(payload, "projects.links")["reason"], "UNSAFE_LINK_DETECTED")
            self._assert_no_leak(proc.stdout + proc.stderr)
        finally:
            for link_path in created:
                subprocess.run(["cmd", "/c", "rmdir", str(link_path)], capture_output=True)
                self.assertFalse(link_path.exists())

    def test_unc_paths_rejected_before_filesystem_access(self) -> None:
        unc_variants = (
            r"\\192.0.2.1\share\vault",
            "//192.0.2.1/share/vault",
            "/\\example.invalid/share/vault",
            "\\/example.invalid/share/vault",
        )
        for bad in unc_variants:
            with self.subTest(role="root", path=bad):
                with mock.patch("os.lstat", side_effect=AssertionError("lstat must not be called for UNC")) as m_lstat:
                    with mock.patch.object(Path, "exists", side_effect=AssertionError("exists must not be called for UNC")):
                        payload, code = run_doctor(bad)
                        self.assertEqual(code, 1)
                        self.assertEqual(payload["status"], FAIL)
                        self.assertEqual(_check_by_id(payload, "core.entries")["reason"], "UNC_PATH_REJECTED")
                        self.assertEqual(m_lstat.call_count, 0)

            with self.subTest(role="snapshot-report", path=bad):
                with mock.patch("os.lstat", side_effect=AssertionError("lstat must not be called for UNC report")) as m_lstat:
                    with mock.patch.object(Path, "exists", side_effect=AssertionError("exists must not be called for UNC report")):
                        payload, code = run_doctor(str(self.vault), snapshot_report=bad, snapshot_source="demo")
                        self.assertEqual(code, 1)
                        self.assertEqual(payload["status"], FAIL)
                        self.assertEqual(_check_by_id(payload, "snapshot.report")["reason"], "UNC_PATH_REJECTED")
                        self.assertEqual(m_lstat.call_count, 0)

    def test_windows_single_slash_and_drive_relative_rejected_vs_normal_relative(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows root-relative/drive-relative path forms only apply on Windows")

        # Control: normal relative path passes.
        rel_proc = _run_cli("doctor", "--root", "vault")
        self.assertEqual(rel_proc.returncode, 0, rel_proc.stderr)
        self.assertEqual(json.loads(rel_proc.stdout)["status"], PASS)

        bad_forms = (r"\vault", "/vault", "C:vault")
        for bad in bad_forms:
            with self.subTest(role="root", path=bad):
                with mock.patch("os.lstat", side_effect=AssertionError("lstat must not be called for unsupported form")) as m_lstat:
                    payload, code = run_doctor(bad)
                    self.assertEqual(code, 1)
                    self.assertEqual(payload["status"], FAIL)
                    self.assertEqual(_check_by_id(payload, "core.entries")["reason"], "UNSUPPORTED_PATH_FORM")
                    self.assertEqual(m_lstat.call_count, 0)

            with self.subTest(role="snapshot-report", path=bad):
                with mock.patch("os.lstat", side_effect=AssertionError("lstat must not be called for unsupported form")) as m_lstat:
                    payload, code = run_doctor(str(self.vault), snapshot_report=bad, snapshot_source="demo")
                    self.assertEqual(code, 1)
                    self.assertEqual(payload["status"], FAIL)
                    self.assertEqual(_check_by_id(payload, "snapshot.report")["reason"], "UNSUPPORTED_PATH_FORM")
                    self.assertEqual(m_lstat.call_count, 0)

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
        for py in OPS_DIR.glob("*.py"):
            _assert_static_offline_imports(py.read_text(encoding="utf-8"), py.name)

        # Negative counterexamples ensure urllib and ctypes exemptions stay minimal.
        with self.assertRaises(AssertionError):
            _assert_static_offline_imports("import urllib.request\n", "fake.py")
        with self.assertRaises(AssertionError):
            _assert_static_offline_imports("from urllib.request import urlopen\n", "fake.py")
        with self.assertRaises(AssertionError):
            _assert_static_offline_imports("import ctypes\n", "fake.py")


if __name__ == "__main__":
    unittest.main()
