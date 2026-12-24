"""Unit and counterexample tests for `ops brief` (Codex counterexample D)."""

from __future__ import annotations

import json
import os
import re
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

from ops import FAIL, PASS, WARN, brief as brief_mod  # noqa: E402
from ops.brief import run_brief_compare, run_brief_confirm, run_brief_show, run_brief_sync  # noqa: E402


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


class BriefTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = _make_work_root()
        self.addCleanup(_cleanup_work_root, self.work)
        self.vault = self.work / "vault"
        self.out_dir = self.work / "mirrors"
        self.record = self.work / "confirm-record.json"
        shutil.copytree(REPO_ROOT / "vault", self.vault)
        self.out_dir.mkdir()
        self.current_rel = "projects/community/CURRENT.md"
        self.current_path = self.vault / "projects" / "community" / "CURRENT.md"

    def _assert_no_host_path_leak(self, text: str) -> None:
        self.assertNotIn(str(self.vault), text)
        self.assertNotIn(str(self.out_dir), text)
        self.assertNotIn(str(self.record), text)
        self.assertNotIn("\\", text)
        self.assertIsNone(re.search(r"(?<![A-Za-z0-9])[A-Za-z]:/", text))

    def test_eol_equivalence_and_matches_offline_digest(self) -> None:
        lf_bytes = b"<!-- current-brief:start -->\nalpha\nbeta\n<!-- current-brief:end -->\n"
        crlf_bytes = lf_bytes.replace(b"\n", b"\r\n")
        self.current_path.write_bytes(lf_bytes)
        doc_lf, warn_lf, code_lf = run_brief_show(str(self.vault), self.current_rel)
        self.assertEqual(code_lf, 0)
        self.assertIsNone(warn_lf)
        assert doc_lf is not None

        self.current_path.write_bytes(crlf_bytes)
        doc_crlf, warn_crlf, code_crlf = run_brief_show(str(self.vault), self.current_rel)
        self.assertEqual(code_crlf, 0)
        self.assertIsNone(warn_crlf)
        self.assertEqual(doc_lf, doc_crlf)
        self.assertIn('source_path: "projects/community/CURRENT.md"', doc_lf)
        self._assert_no_host_path_leak(doc_lf)

        # Matches legacy offline/offline.py brief revision
        old_proc = subprocess.run(
            [sys.executable, "-IB", str(REPO_ROOT / "offline" / "offline.py"), "brief", "CURRENT.md"],
            cwd=str(self.current_path.parent),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(old_proc.returncode, 0, old_proc.stderr)
        rev_match = re.search(r"source_revision_id: ([0-9A-F]{64})", doc_lf)
        assert rev_match is not None
        self.assertIn(f"source_revision_id: {rev_match.group(1)}", old_proc.stdout)

    def test_full_lifecycle_idempotent_sync_confirm_and_preserve_old(self) -> None:
        # 1) First sync writes mirror
        p1, c1 = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(c1, 0)
        self.assertEqual(p1["status"], PASS)
        self.assertTrue(p1["written"])
        short1 = p1["short_revision_id"]
        full1 = p1["source_revision_id"]
        mirror1 = self.out_dir / f"current-brief_{short1}.md"
        self.assertTrue(mirror1.is_file())
        mirror1_bytes = mirror1.read_bytes()
        self._assert_no_host_path_leak(mirror1_bytes.decode("utf-8"))
        self._assert_no_host_path_leak(json.dumps(p1))

        # 2) Second sync same content is a no-op
        mtime1 = mirror1.stat().st_mtime_ns
        p2, c2 = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(c2, 0)
        self.assertEqual(p2["reason"], "ALREADY_SYNCED")
        self.assertFalse(p2["written"])
        self.assertEqual(mirror1.stat().st_mtime_ns, mtime1)

        # 3) Compare passes
        pcmp, ccmp = run_brief_compare(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(ccmp, 0)
        self.assertTrue(pcmp["match"])

        # 4) Confirm writes local declaration
        pcfm, ccfm = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), full1, str(self.record))
        self.assertEqual(ccfm, 0)
        self.assertTrue(pcfm["recorded"])
        rec_text = self.record.read_text(encoding="utf-8")
        rec_obj = json.loads(rec_text)
        self.assertEqual(rec_obj["declaration"], "LOCAL_MANUAL_CONFIRMATION")
        self.assertEqual(rec_obj["source_revision_id"], full1)
        self._assert_no_host_path_leak(rec_text)

        # 5) Update CURRENT.md and sync v2 -> old mirror1 stays untouched
        self.current_path.write_text(
            "<!-- current-brief:start -->\n- updated step v2\n<!-- current-brief:end -->\n",
            encoding="utf-8",
        )
        p3, c3 = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(c3, 0)
        self.assertTrue(p3["written"])
        self.assertNotEqual(p3["short_revision_id"], short1)
        self.assertTrue(mirror1.is_file())
        self.assertEqual(mirror1.read_bytes(), mirror1_bytes)

        # 6) Stale confirmation against updated CURRENT.md is rejected without touching record
        stale_rec_before = self.record.read_bytes()
        pstale, cstale = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), full1, str(self.record))
        self.assertEqual(cstale, 1)
        self.assertEqual(pstale["reason"], "REVISION_MISMATCH")
        self.assertEqual(self.record.read_bytes(), stale_rec_before)

    def test_long_current_warns_across_commands(self) -> None:
        long_lines = "\n".join(f"- item {i}" for i in range(160))
        self.current_path.write_text(f"<!-- current-brief:start -->\n{long_lines}\n<!-- current-brief:end -->\n", encoding="utf-8")

        proc_show = _run_cli("brief", "show", "--root", str(self.vault), "--current", self.current_rel)
        self.assertEqual(proc_show.returncode, 0)
        self.assertEqual(json.loads(proc_show.stderr)["reason"], "LONG_CURRENT")

        p_sync, c_sync = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(c_sync, 0)
        self.assertEqual(p_sync["status"], WARN)
        self.assertEqual(p_sync["reason"], "LONG_CURRENT")

        p_cmp, c_cmp = run_brief_compare(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(c_cmp, 0)
        self.assertEqual(p_cmp["status"], WARN)
        self.assertEqual(p_cmp["reason"], "LONG_CURRENT")

    def test_same_short_id_conflict_and_missing_source_rejected(self) -> None:
        # Conflict: pre-existing mirror file with different content
        p_init, _ = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        short_rev = p_init["short_revision_id"]
        full_rev = p_init["source_revision_id"]
        mirror = self.out_dir / f"current-brief_{short_rev}.md"
        tampered = mirror.read_bytes() + b"tamper"
        mirror.write_bytes(tampered)

        ps, cs = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(cs, 1)
        self.assertEqual(ps["reason"], "POINTER_MISMATCH")
        self.assertFalse(ps["written"])
        self.assertEqual(mirror.read_bytes(), tampered)

        pc, cc = run_brief_compare(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(cc, 1)
        self.assertEqual(pc["reason"], "POINTER_MISMATCH")

        pm, cm = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), full_rev, str(self.record))
        self.assertEqual(cm, 1)
        self.assertEqual(pm["reason"], "POINTER_MISMATCH")
        self.assertFalse(self.record.exists())

        # Missing source
        self.current_path.unlink()
        doc, err, code = run_brief_show(str(self.vault), self.current_rel)
        self.assertIsNone(doc)
        self.assertEqual(code, 1)
        assert err is not None
        self.assertEqual(err["reason"], "CURRENT_UNVERIFIED")

    def test_source_changed_before_publish_and_midwrite_failure_leave_no_artifacts(self) -> None:
        def mutate_source() -> None:
            self.current_path.write_text(
                "<!-- current-brief:start -->\n- mutated concurrently\n<!-- current-brief:end -->\n",
                encoding="utf-8",
            )

        with mock.patch.object(brief_mod, "_before_publish_hook", mutate_source):
            payload, code = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(code, 1)
        self.assertEqual(payload["reason"], "SOURCE_CHANGED_DURING_SYNC")
        self.assertEqual(list(self.out_dir.iterdir()), [])

        # Mid-write fsync failure leaves no mirror or temp part file
        with mock.patch("ops.brief.os.fsync", side_effect=OSError("disk full")):
            payload2, code2 = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(code2, 1)
        self.assertEqual(payload2["reason"], "WRITE_FAILED")
        self.assertEqual(list(self.out_dir.iterdir()), [])

    def test_isolation_unc_path_forms_and_cli_arg_privacy(self) -> None:
        # --out-dir inside vault rejected
        inner_dir = self.vault / "mirrors-inside"
        inner_dir.mkdir()
        p_in, c_in = run_brief_sync(str(self.vault), self.current_rel, str(inner_dir))
        self.assertEqual(c_in, 1)
        self.assertEqual(p_in["reason"], "UNSAFE_OUTPUT_DIR")

        # --record inside vault rejected
        doc, _warn, _ = run_brief_show(str(self.vault), self.current_rel)
        assert doc is not None
        rev = re.search(r"source_revision_id: ([0-9A-F]{64})", doc).group(1)  # type: ignore[union-attr]
        p_rec, c_rec = run_brief_confirm(
            str(self.vault), self.current_rel, str(self.out_dir), rev, str(self.vault / "rec.json")
        )
        self.assertEqual(c_rec, 1)
        self.assertEqual(p_rec["reason"], "UNSAFE_RECORD_PATH")

        # UNC variants rejected with zero IO
        for bad in (r"\\192.0.2.1\share\x", "//192.0.2.1/share/x", "/\\example.invalid/x", "\\/example.invalid/x"):
            with mock.patch("os.lstat", side_effect=AssertionError("lstat must not be called for UNC")) as m_lstat:
                p_u, c_u = run_brief_sync(str(self.vault), self.current_rel, bad)
                self.assertEqual(c_u, 1)
                self.assertEqual(p_u["reason"], "UNC_PATH_REJECTED")
                self.assertEqual(m_lstat.call_count, 0)

        # Windows root-relative / drive-relative rejected with zero IO
        if os.name == "nt":
            for bad in (r"\mirrors", "/mirrors", "C:mirrors"):
                with mock.patch("os.lstat", side_effect=AssertionError("lstat must not be called")) as m_lstat:
                    p_w, c_w = run_brief_sync(str(self.vault), self.current_rel, bad)
                    self.assertEqual(c_w, 1)
                    self.assertEqual(p_w["reason"], "UNSUPPORTED_PATH_FORM")
                    self.assertEqual(m_lstat.call_count, 0)

        # Invalid --current traversal rejected
        for bad_rel in ("../CURRENT.md", "projects/community/README.md", "projects/%2e%2e/CURRENT.md", r"projects\community\CURRENT.md"):
            doc, err, code = run_brief_show(str(self.vault), bad_rel)
            self.assertIsNone(doc)
            self.assertEqual(code, 1)
            assert err is not None
            self.assertEqual(err["reason"], "INVALID_CURRENT_PATH")

        # CLI bad revision does not echo canary
        proc = _run_cli(
            "brief", "confirm", "--root", str(self.vault), "--current", self.current_rel,
            "--out-dir", str(self.out_dir), "--revision", "CANARY_BAD_REV_999", "--record", str(self.record),
        )
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("CANARY_BAD_REV_999", proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stderr)["reason"], "INVALID_REVISION")

    def test_windows_real_junction_brief_entries_rejected(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows junction test requires Windows")

        real_parent = self.work / "real-parent"
        sub_vault = real_parent / "sub-vault"
        sub_out = real_parent / "sub-out"
        shutil.copytree(self.vault, sub_vault)
        sub_out.mkdir()
        junc = self.work / "junc-brief"
        mk = subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(real_parent)], capture_output=True, text=True)
        if mk.returncode != 0:
            self.skipTest(f"mklink /J unavailable: {mk.returncode}")
        try:
            p1, c1 = run_brief_sync(str(junc / "sub-vault"), self.current_rel, str(self.out_dir))
            self.assertEqual(c1, 1)
            self.assertEqual(p1["reason"], "UNSAFE_LINK_DETECTED")

            p2, c2 = run_brief_sync(str(self.vault), self.current_rel, str(junc / "sub-out"))
            self.assertEqual(c2, 1)
            self.assertEqual(p2["reason"], "UNSAFE_LINK_DETECTED")

            p3, c3 = run_brief_confirm(
                str(self.vault), self.current_rel, str(self.out_dir), "A" * 64, str(junc / "sub-out" / "rec.json")
            )
            self.assertEqual(c3, 1)
            self.assertEqual(p3["reason"], "UNSAFE_LINK_DETECTED")
        finally:
            subprocess.run(["cmd", "/c", "rmdir", str(junc)], capture_output=True)
            self.assertFalse(junc.exists())


if __name__ == "__main__":
    unittest.main()
