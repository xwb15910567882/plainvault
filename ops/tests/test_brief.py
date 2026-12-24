"""Unit and counterexample tests for `ops brief` (Codex counterexample D & V1.0-03 fixes)."""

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
        lf_bytes = b"<!-- current-brief:start -->\nalpha\nhttps://example.invalid/doc\n<!-- current-brief:end -->\n"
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
        self.assertTrue(p1["published"])
        self.assertTrue(p1["readback_verified"])
        short1 = p1["short_revision_id"]
        full1 = p1["source_revision_id"]
        mirror1 = self.out_dir / f"current-brief_{short1}.md"
        mirror1_bytes = mirror1.read_bytes()
        self._assert_no_host_path_leak(mirror1_bytes.decode("utf-8"))

        # 2) Second sync same content is a no-op
        mtime1 = mirror1.stat().st_mtime_ns
        p2, c2 = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(c2, 0)
        self.assertEqual(p2["reason"], "ALREADY_SYNCED")
        self.assertFalse(p2["written"])
        self.assertFalse(p2["published"])
        self.assertTrue(p2["readback_verified"])
        self.assertEqual(mirror1.stat().st_mtime_ns, mtime1)

        # 3) Compare passes
        pcmp, ccmp = run_brief_compare(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(ccmp, 0)
        self.assertTrue(pcmp["match"])

        # 4) Confirm creates local declaration
        pcfm, ccfm = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), full1, str(self.record))
        self.assertEqual(ccfm, 0)
        self.assertTrue(pcfm["recorded"])
        self.assertTrue(pcfm["published"])
        self.assertTrue(pcfm["readback_verified"])
        rec1_bytes = self.record.read_bytes()
        self._assert_no_host_path_leak(rec1_bytes.decode("utf-8"))

        # 5) Identical confirm is a no-op
        rec_mtime = self.record.stat().st_mtime_ns
        p_same, c_same = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), full1, str(self.record))
        self.assertEqual(c_same, 0)
        self.assertEqual(p_same["reason"], "ALREADY_CONFIRMED")
        self.assertFalse(p_same["recorded"])
        self.assertFalse(p_same["published"])
        self.assertEqual(self.record.stat().st_mtime_ns, rec_mtime)

        # 6) Update CURRENT.md and sync v2 -> old mirror1 untouched; stale revision rejected
        self.current_path.write_text(
            "<!-- current-brief:start -->\n- updated step v2\n<!-- current-brief:end -->\n",
            encoding="utf-8",
        )
        p3, c3 = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(c3, 0)
        full2 = p3["source_revision_id"]
        self.assertEqual(mirror1.read_bytes(), mirror1_bytes)

        pstale, cstale = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), full1, str(self.record))
        self.assertEqual(cstale, 1)
        self.assertEqual(pstale["reason"], "REVISION_MISMATCH")
        self.assertEqual(self.record.read_bytes(), rec1_bytes)

        # 7) Reusing v1 record path for v2 must NOT overwrite v1 record
        pconf, cconf = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), full2, str(self.record))
        self.assertEqual(cconf, 1)
        self.assertEqual(pconf["reason"], "RECORD_CONFLICT")
        self.assertFalse(pconf["recorded"])
        self.assertEqual(self.record.read_bytes(), rec1_bytes)

    def test_confirm_never_overwrites_mirror_or_unrelated_file(self) -> None:
        p1, c1 = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(c1, 0)
        short1 = p1["short_revision_id"]
        full1 = p1["source_revision_id"]
        mirror1 = self.out_dir / f"current-brief_{short1}.md"
        mirror_before = mirror1.read_bytes()

        # Pointing --record to the mirror itself must be rejected
        pm, cm = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), full1, str(mirror1))
        self.assertEqual(cm, 1)
        self.assertEqual(pm["reason"], "RECORD_CONFLICTS_WITH_MIRROR")
        self.assertFalse(pm["recorded"])
        self.assertEqual(mirror1.read_bytes(), mirror_before)

        # Pointing --record to an unrelated existing file must be rejected
        unrelated = self.work / "unrelated.txt"
        unrelated.write_bytes(b"KEEP_ME_INTACT")
        pu, cu = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), full1, str(unrelated))
        self.assertEqual(cu, 1)
        self.assertEqual(pu["reason"], "RECORD_CONFLICT")
        self.assertFalse(pu["recorded"])
        self.assertEqual(unrelated.read_bytes(), b"KEEP_ME_INTACT")

    def test_exclusive_publish_failure_and_readback_failure_distinguished(self) -> None:
        # 1) os.link unsupported -> no fallback overwrite, clean temp
        with mock.patch("ops.brief.os.link", side_effect=OSError("hardlink unsupported")):
            ps, cs = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(cs, 1)
        self.assertEqual(ps["reason"], "EXCLUSIVE_PUBLISH_UNSUPPORTED")
        self.assertFalse(ps["published"])
        self.assertEqual(list(self.out_dir.iterdir()), [])

        # 2) os.link FileExistsError on sync -> POINTER_MISMATCH, clean temp
        with mock.patch("ops.brief.os.link", side_effect=FileExistsError("exists")):
            ps2, cs2 = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(cs2, 1)
        self.assertEqual(ps2["reason"], "POINTER_MISMATCH")
        self.assertFalse(ps2["published"])
        self.assertEqual(list(self.out_dir.iterdir()), [])

        # 3) Normal sync, then os.link unsupported & FileExistsError on confirm
        p_ok, _ = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        full_rev = p_ok["source_revision_id"]
        short_rev = p_ok["short_revision_id"]
        mirror = self.out_dir / f"current-brief_{short_rev}.md"

        with mock.patch("ops.brief.os.link", side_effect=OSError("hardlink unsupported")):
            pc, cc = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), full_rev, str(self.record))
        self.assertEqual(cc, 1)
        self.assertEqual(pc["reason"], "EXCLUSIVE_PUBLISH_UNSUPPORTED")
        self.assertFalse(pc["published"])
        self.assertFalse(self.record.exists())

        with mock.patch("ops.brief.os.link", side_effect=FileExistsError("exists")):
            pc2, cc2 = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), full_rev, str(self.record))
        self.assertEqual(cc2, 1)
        self.assertEqual(pc2["reason"], "RECORD_CONFLICT")
        self.assertFalse(pc2["published"])
        self.assertFalse(self.record.exists())

        # 4) Sync post-publish readback failure distinguishes published=True
        mirror.unlink()
        orig_read = brief_mod._read_regular_bytes
        calls = {"n": 0}

        def fail_second_read(path: Path):
            calls["n"] += 1
            if path == mirror:
                return None, "UNREADABLE_FILE"
            return orig_read(path)

        with mock.patch.object(brief_mod, "_read_regular_bytes", side_effect=fail_second_read):
            prb, crb = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(crb, 1)
        self.assertEqual(prb["reason"], "PUBLISHED_READBACK_UNVERIFIED")
        self.assertTrue(prb["published"])
        self.assertTrue(prb["written"])
        self.assertFalse(prb["readback_verified"])
        self.assertTrue(mirror.exists())

        # 5) Confirm post-publish readback failure distinguishes published=True
        def fail_record_read(path: Path):
            if path == self.record:
                return None, "UNREADABLE_FILE"
            return orig_read(path)

        with mock.patch.object(brief_mod, "_read_regular_bytes", side_effect=fail_record_read):
            prb2, crb2 = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), full_rev, str(self.record))
        self.assertEqual(crb2, 1)
        self.assertEqual(prb2["reason"], "PUBLISHED_READBACK_UNVERIFIED")
        self.assertTrue(prb2["published"])
        self.assertTrue(prb2["recorded"])
        self.assertFalse(prb2["readback_verified"])
        self.assertTrue(self.record.exists())

    def test_current_rel_preflight_zero_io_across_all_commands(self) -> None:
        bad_currents = (
            (r"\\example.invalid\share\CURRENT.md", "UNC_PATH_REJECTED"),
            ("//example.invalid/share/CURRENT.md", "UNC_PATH_REJECTED"),
            ("/\\example.invalid/share/CURRENT.md", "UNC_PATH_REJECTED"),
            ("\\/example.invalid/share/CURRENT.md", "UNC_PATH_REJECTED"),
            ("/vault/CURRENT.md", "INVALID_CURRENT_PATH"),
            ("C:/vault/CURRENT.md", "INVALID_CURRENT_PATH"),
            (r"\vault\CURRENT.md", "INVALID_CURRENT_PATH"),
            ("C:CURRENT.md", "INVALID_CURRENT_PATH"),
            ("../CURRENT.md", "INVALID_CURRENT_PATH"),
            ("projects/../CURRENT.md", "INVALID_CURRENT_PATH"),
        )
        rev = "A" * 64
        for bad_rel, expected_reason in bad_currents:
            with self.subTest(bad_rel=bad_rel):
                with mock.patch("os.lstat", side_effect=AssertionError("lstat must not run before current preflight")) as m_lstat:
                    with mock.patch.object(Path, "exists", side_effect=AssertionError("exists must not run before current preflight")):
                        doc, err, code = run_brief_show(str(self.vault), bad_rel)
                        self.assertIsNone(doc)
                        self.assertEqual(code, 1)
                        assert err is not None
                        self.assertEqual(err["reason"], expected_reason)

                        p_cmp, c_cmp = run_brief_compare(str(self.vault), bad_rel, str(self.out_dir))
                        self.assertEqual(c_cmp, 1)
                        self.assertEqual(p_cmp["reason"], expected_reason)

                        p_syn, c_syn = run_brief_sync(str(self.vault), bad_rel, str(self.out_dir))
                        self.assertEqual(c_syn, 1)
                        self.assertEqual(p_syn["reason"], expected_reason)

                        p_cfm, c_cfm = run_brief_confirm(str(self.vault), bad_rel, str(self.out_dir), rev, str(self.record))
                        self.assertEqual(c_cfm, 1)
                        self.assertEqual(p_cfm["reason"], expected_reason)
                        self.assertEqual(m_lstat.call_count, 0)

    def test_same_short_id_conflict_and_missing_source_rejected(self) -> None:
        # Conflict: pre-existing mirror file with different content
        p_init, c_init = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(c_init, 0)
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

        # Missing source across commands
        self.current_path.unlink()
        doc, err, code = run_brief_show(str(self.vault), self.current_rel)
        self.assertIsNone(doc)
        self.assertEqual(code, 1)
        assert err is not None
        self.assertEqual(err["reason"], "CURRENT_UNVERIFIED")

        p_ms, c_ms = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(c_ms, 1)
        self.assertEqual(p_ms["reason"], "CURRENT_UNVERIFIED")

        p_mc, c_mc = run_brief_compare(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(c_mc, 1)
        self.assertEqual(p_mc["reason"], "CURRENT_UNVERIFIED")

        p_mf, c_mf = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), full_rev, str(self.record))
        self.assertEqual(c_mf, 1)
        self.assertEqual(p_mf["reason"], "CURRENT_UNVERIFIED")

    def test_private_path_guard_in_body_and_source_rel(self) -> None:
        # 0) Ordinary web URLs (including /home/ segment and CJK path) must pass
        self.current_path.write_text(
            "<!-- current-brief:start -->\n- link: https://example.invalid/a/b and https://example.invalid/home/page and https://example.invalid/home/文档\n<!-- current-brief:end -->\n",
            encoding="utf-8",
        )
        doc_ok, _warn_ok, code_ok = run_brief_show(str(self.vault), self.current_rel)
        self.assertEqual(code_ok, 0)
        assert doc_ok is not None
        p_ok_sync, c_ok_sync = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(c_ok_sync, 0)
        self.assertTrue(p_ok_sync["written"])
        for leftover in list(self.out_dir.iterdir()):
            leftover.unlink()

        # 1) Body containing synthetic private host paths (including Unicode/Chinese, file://, and after CJK punctuation)
        body_samples = (
            "C:/Users/SYNTHETIC_ONLY/item",
            "/home/synthetic_user/notes.md",
            r"\\fileserver\share\doc.md",
            "projects/.codex/sessions.jsonl",
            r"\\server\资料\notes",
            "//主机/share/notes",
            "/home/示例/work",
            "~/中文/notes",
            "~/δοκιμή/笔记",
            "file:///C:/Users/示例/笔记",
            "file:///home/示例/笔记",
            "https://example.invalid/a，路径：/home/示例/笔记",
        )
        dummy_rev = "A" * 64
        for sample in body_samples:
            with self.subTest(sample=sample):
                self.current_path.write_text(
                    f"<!-- current-brief:start -->\n- ref: {sample}\n<!-- current-brief:end -->\n",
                    encoding="utf-8",
                )
                doc, err, code = run_brief_show(str(self.vault), self.current_rel)
                self.assertIsNone(doc)
                self.assertEqual(code, 1)
                assert err is not None
                self.assertEqual(err["reason"], "PRIVATE_PATH_DETECTED")
                self.assertNotIn(sample, json.dumps(err, ensure_ascii=False))

                ps, cs = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
                self.assertEqual(cs, 1)
                self.assertEqual(ps["reason"], "PRIVATE_PATH_DETECTED")
                self.assertNotIn(sample, json.dumps(ps, ensure_ascii=False))
                self.assertEqual(list(self.out_dir.iterdir()), [])

                pcmp, ccmp = run_brief_compare(str(self.vault), self.current_rel, str(self.out_dir))
                self.assertEqual(ccmp, 1)
                self.assertEqual(pcmp["reason"], "PRIVATE_PATH_DETECTED")
                self.assertNotIn(sample, json.dumps(pcmp, ensure_ascii=False))

                pcfm, ccfm = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), dummy_rev, str(self.record))
                self.assertEqual(ccfm, 1)
                self.assertEqual(pcfm["reason"], "PRIVATE_PATH_DETECTED")
                self.assertNotIn(sample, json.dumps(pcfm, ensure_ascii=False))
                self.assertFalse(self.record.exists())

        # 2) Relative source path containing identifiable private directory segment
        bad_dir = self.vault / "projects" / "Users" / "demo"
        bad_dir.mkdir(parents=True)
        (bad_dir / "CURRENT.md").write_text(
            "<!-- current-brief:start -->\n- clean body\n<!-- current-brief:end -->\n",
            encoding="utf-8",
        )
        doc, err, code = run_brief_show(str(self.vault), "projects/Users/demo/CURRENT.md")
        self.assertIsNone(doc)
        self.assertEqual(code, 1)
        assert err is not None
        self.assertEqual(err["reason"], "PRIVATE_PATH_DETECTED")

    def test_source_changed_before_publish_on_sync_and_confirm(self) -> None:
        def mutate_source() -> None:
            self.current_path.write_text(
                "<!-- current-brief:start -->\n- mutated concurrently\n<!-- current-brief:end -->\n",
                encoding="utf-8",
            )

        with mock.patch.object(brief_mod, "_before_publish_hook", mutate_source):
            payload, code = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(code, 1)
        self.assertEqual(payload["reason"], "SOURCE_CHANGED_DURING_SYNC")
        self.assertFalse(payload["published"])
        self.assertEqual(list(self.out_dir.iterdir()), [])

        # Sync current mutated version, then mutate before confirm publish
        p_ok, c_ok = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(c_ok, 0)
        full_rev = p_ok["source_revision_id"]

        def mutate_again() -> None:
            self.current_path.write_text(
                "<!-- current-brief:start -->\n- mutated before confirm\n<!-- current-brief:end -->\n",
                encoding="utf-8",
            )

        with mock.patch.object(brief_mod, "_before_confirm_publish_hook", mutate_again):
            pc, cc = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), full_rev, str(self.record))
        self.assertEqual(cc, 1)
        self.assertEqual(pc["reason"], "SOURCE_CHANGED_DURING_CONFIRM")
        self.assertFalse(pc["published"])
        self.assertFalse(self.record.exists())
        self.assertEqual([p.name for p in self.work.glob(".tmp-confirm-*.part")], [])

        # Mid-write fsync failure leaves no mirror or temp part file
        with mock.patch("ops.brief.os.fsync", side_effect=OSError("disk full")):
            self.current_path.write_text(
                "<!-- current-brief:start -->\n- fresh v3\n<!-- current-brief:end -->\n",
                encoding="utf-8",
            )
            payload2, code2 = run_brief_sync(str(self.vault), self.current_rel, str(self.out_dir))
        self.assertEqual(code2, 1)
        self.assertEqual(payload2["reason"], "WRITE_FAILED")
        self.assertEqual([p.name for p in self.out_dir.glob(".tmp-*")], [])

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

    def test_isolation_and_cli_arg_privacy(self) -> None:
        inner_dir = self.vault / "mirrors-inside"
        inner_dir.mkdir()
        p_in, c_in = run_brief_sync(str(self.vault), self.current_rel, str(inner_dir))
        self.assertEqual(c_in, 1)
        self.assertEqual(p_in["reason"], "UNSAFE_OUTPUT_DIR")

        doc, _warn, _ = run_brief_show(str(self.vault), self.current_rel)
        assert doc is not None
        rev = re.search(r"source_revision_id: ([0-9A-F]{64})", doc).group(1)  # type: ignore[union-attr]
        p_rec, c_rec = run_brief_confirm(
            str(self.vault), self.current_rel, str(self.out_dir), rev, str(self.vault / "rec.json")
        )
        self.assertEqual(c_rec, 1)
        self.assertEqual(p_rec["reason"], "UNSAFE_RECORD_PATH")

        # UNC variants for --out-dir and --record rejected with zero IO
        for bad in (r"\\192.0.2.1\share\x", "//192.0.2.1/share/x", "/\\example.invalid/x", "\\/example.invalid/x"):
            with mock.patch("os.lstat", side_effect=AssertionError("lstat must not be called for UNC")) as m_lstat:
                p_u, c_u = run_brief_sync(str(self.vault), self.current_rel, bad)
                self.assertEqual(c_u, 1)
                self.assertEqual(p_u["reason"], "UNC_PATH_REJECTED")
                p_ur, c_ur = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), rev, bad)
                self.assertEqual(c_ur, 1)
                self.assertEqual(p_ur["reason"], "UNC_PATH_REJECTED")
                self.assertEqual(m_lstat.call_count, 0)

        # Windows root-relative / drive-relative for --out-dir and --record rejected with zero IO
        if os.name == "nt":
            for bad in (r"\mirrors", "/mirrors", "C:mirrors"):
                with mock.patch("os.lstat", side_effect=AssertionError("lstat must not be called")) as m_lstat:
                    p_w, c_w = run_brief_sync(str(self.vault), self.current_rel, bad)
                    self.assertEqual(c_w, 1)
                    self.assertEqual(p_w["reason"], "UNSUPPORTED_PATH_FORM")
                    p_wr, c_wr = run_brief_confirm(str(self.vault), self.current_rel, str(self.out_dir), rev, bad)
                    self.assertEqual(c_wr, 1)
                    self.assertEqual(p_wr["reason"], "UNSUPPORTED_PATH_FORM")
                    self.assertEqual(m_lstat.call_count, 0)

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
