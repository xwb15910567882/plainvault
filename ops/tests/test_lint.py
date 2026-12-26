"""Unit and CLI tests for P3 (`ops lint` + Contract 3 + B02/B03/B07/B08/B09/C02/C03/C04/A08/R2/R3)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ops import FAIL, NOT_CONFIGURED, PASS, UNKNOWN, WARN  # noqa: E402
from ops import doctor as doctor_mod  # noqa: E402
from ops import governance as gov_mod  # noqa: E402
from ops import lint as lint_mod  # noqa: E402
from ops import safe_io as safe_io_mod  # noqa: E402
from ops.lint import (  # noqa: E402
    compute_report_sha256,
    promote_lint_report,
    run_lint,
    verify_lint_report,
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
        [sys.executable, "-B", "-X", "utf8", "-m", "ops", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _check(report: dict[str, object], check_id: str) -> dict[str, object]:
    for item in report["checks"]:  # type: ignore[union-attr]
        if item["id"] == check_id:
            return item
    raise AssertionError(f"missing check id: {check_id}")


def _build_v2_vault(root: Path, *, include_user: bool = True) -> None:
    for d in (
        "01-Profile-个人档案",
        "02-Projects-项目/alpha",
        "03-Inbox-收件箱/Candidates-候选",
        "03-Inbox-收件箱/Pending-待确认",
        "03-Inbox-收件箱/收集箱",
        "04-Archive-归档/History-历史版本",
        "04-Archive-归档/受限历史",
        "05-System-系统/State-状态",
        "05-System-系统/Templates-模板",
    ):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "AGENTS.md").write_text("# AGENTS\n\n短入口。\n", encoding="utf-8")
    (root / "AI-POLICY.md").write_text("# AI-POLICY\n\n核心规则。\n", encoding="utf-8")
    (root / "AI-INDEX.md").write_text(
        "| Alpha | 拆分 | [README](02-Projects-项目/alpha/README.md) | [CURRENT](02-Projects-项目/alpha/CURRENT.md) |\n",
        encoding="utf-8",
    )
    (root / "02-Projects-项目/alpha/README.md").write_text("# Alpha\n[CURRENT](CURRENT.md)\n", encoding="utf-8")
    (root / "02-Projects-项目/alpha/CURRENT.md").write_text(
        "# Alpha CURRENT\n<!-- current-brief:start -->\n唯一下一步：核查。\n<!-- current-brief:end -->\n",
        encoding="utf-8",
    )
    (root / "02-Projects-项目/alpha/DECISIONS.md").write_text("# Alpha DECISIONS\n", encoding="utf-8")
    if include_user:
        (root / "01-Profile-个人档案/USER.md").write_text("USER_L2_SENTINEL_998877\n", encoding="utf-8")
    (root / "04-Archive-归档/受限历史/old.md").write_text("HISTORY_SENTINEL_445566\n", encoding="utf-8")


class LintTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = _make_work_root()
        self.addCleanup(_cleanup_work_root, self.work)
        self.vault = self.work / "vault"
        shutil.copytree(REPO_ROOT / "vault", self.vault)

    def test_starter_vault_lint_passes_and_is_readonly(self) -> None:
        before = {
            p.relative_to(self.vault).as_posix(): p.read_bytes()
            for p in sorted(self.vault.rglob("*"))
            if p.is_file()
        }
        out_json = self.work / "starter-report.json"
        proc = _run_cli("lint", "--root", str(self.vault), "--json-out", str(out_json), "--run-id", "starter-001")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        after = {
            p.relative_to(self.vault).as_posix(): p.read_bytes()
            for p in sorted(self.vault.rglob("*"))
            if p.is_file()
        }
        self.assertEqual(before, after)
        rep = json.loads(proc.stdout)
        self.assertEqual(rep["schema_version"], 1)
        self.assertEqual(rep["run_id"], "starter-001")
        self.assertEqual(rep["status"], PASS)
        self.assertEqual(rep["exit_code"], 0)
        self.assertEqual(rep["warn_count"], 0)
        self.assertEqual(rep["fail_count"], 0)
        self.assertEqual(rep["unknown_count"], 0)
        self.assertNotIn("社区活动报名项目", proc.stdout)
        self.assertNotIn("registration-v0.2.md", proc.stdout)

        # Verify persisted report matches recomputed SHA-256
        verified, err = verify_lint_report(out_json, expected_run_id="starter-001", expected_exit_code=0)
        self.assertIsNone(err)
        self.assertIsNotNone(verified)

        # --gate and --quiet outputs
        proc_gate = _run_cli("lint", "--root", str(self.vault), "--gate", "--run-id", "starter-gate")
        self.assertEqual(proc_gate.returncode, 0)
        gate_obj = json.loads(proc_gate.stdout)
        self.assertTrue(gate_obj["gate_passed"])
        self.assertEqual(gate_obj["status"], PASS)

        proc_quiet = _run_cli("lint", "--root", str(self.vault), "--quiet", "--run-id", "starter-quiet")
        self.assertEqual(proc_quiet.returncode, 0)
        quiet_obj = json.loads(proc_quiet.stdout)
        self.assertTrue(all(c["status"] == NOT_CONFIGURED for c in quiet_obj["checks"]), quiet_obj["checks"])

    def test_b02_no_whole_vault_hashing_and_c02_layouts_and_thresholds(self) -> None:
        v2 = self.work / "v2-vault"
        _build_v2_vault(v2, include_user=True)

        # governance rejects V2 profile dir just like legacy personal dir
        _res_g, err_g = gov_mod._validate_rel_inside_vault("01-Profile-个人档案/USER.md")
        self.assertEqual(err_g, "PERSONAL_DIR_FORBIDDEN")

        # doctor recognizes V2 split project without breaking legacy thresholds
        doc_res, doc_code = doctor_mod.run_doctor(str(v2))
        self.assertEqual(doc_code, 0, doc_res)
        self.assertEqual(doc_res["status"], PASS)

        # B02: raising inside safe_io.sha256_bytes MUST NOT break lint (zero vault file hashing)
        orig_read = lint_mod.read_restricted_bytes
        read_paths: list[str] = []

        def _spy_read(root_p: Path, rel_p: str, **kwargs: object):
            read_paths.append(rel_p)
            return orig_read(root_p, rel_p, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(safe_io_mod, "sha256_bytes", side_effect=AssertionError("vault hashing forbidden")):
            with mock.patch.object(lint_mod, "read_restricted_bytes", side_effect=_spy_read):
                rep, code = run_lint(str(v2), today_str="2026-12-26")
        self.assertEqual(code, 0, rep)
        self.assertEqual(rep["layout"], "v2")
        self.assertFalse(any("USER.md" in p or "受限历史" in p for p in read_paths), read_paths)
        self.assertNotIn("USER_L2_SENTINEL_998877", json.dumps(rep, ensure_ascii=False))
        self.assertNotIn("HISTORY_SENTINEL_445566", json.dumps(rep, ensure_ascii=False))

        # Missing V2 USER.md -> WARN without opening USER.md
        (v2 / "01-Profile-个人档案/USER.md").unlink()
        rep_nu, code_nu = run_lint(str(v2), today_str="2026-12-26")
        self.assertEqual(code_nu, 1)
        self.assertEqual(_check(rep_nu, "core.entries")["status"], WARN)
        self.assertEqual(_check(rep_nu, "core.entries")["reason"], "USER_FILE_MISSING")

        # Restore USER.md; test exact lint thresholds vs doctor 150/20480
        (v2 / "01-Profile-个人档案/USER.md").write_text("ok\n", encoding="utf-8")

        # AI-POLICY bytes: 20000 PASS, 20001 WARN, 23500 WARN, 23501 FAIL
        pol = v2 / "AI-POLICY.md"
        for size, exp_status, exp_code in (
            (20000, PASS, 0),
            (20001, WARN, 1),
            (23500, WARN, 1),
            (23501, FAIL, 2),
        ):
            pol.write_bytes(b"a" * size)
            rp, cp = run_lint(str(v2), today_str="2026-12-26")
            self.assertEqual(cp, exp_code, (size, rp))
            self.assertEqual(_check(rp, "core.entries")["status"], exp_status, size)
        pol.write_text("# AI-POLICY\n", encoding="utf-8")

        # AGENTS lines & bytes: 30 lines PASS, 31 WARN; 4096 B PASS, 4097 B WARN
        ag = v2 / "AGENTS.md"
        ag.write_text("\n".join(f"L{i}" for i in range(30)) + "\n", encoding="utf-8")
        self.assertEqual(_check(run_lint(str(v2), today_str="2026-12-26")[0], "core.entries")["status"], PASS)
        ag.write_text("\n".join(f"L{i}" for i in range(31)) + "\n", encoding="utf-8")
        self.assertEqual(_check(run_lint(str(v2), today_str="2026-12-26")[0], "core.entries")["status"], WARN)
        ag.write_bytes(b"a" * 4096)
        self.assertEqual(_check(run_lint(str(v2), today_str="2026-12-26")[0], "core.entries")["status"], PASS)
        ag.write_bytes(b"a" * 4097)
        self.assertEqual(_check(run_lint(str(v2), today_str="2026-12-26")[0], "core.entries")["status"], WARN)
        ag.write_text("# AGENTS\n", encoding="utf-8")

        # CURRENT lines & bytes: 120 PASS, 121 WARN; 16384 PASS, 16385 WARN
        cur = v2 / "02-Projects-项目/alpha/CURRENT.md"
        cur.write_text("\n".join(f"C{i}" for i in range(120)) + "\n", encoding="utf-8")
        self.assertEqual(_check(run_lint(str(v2), today_str="2026-12-26")[0], "projects.current")["status"], PASS)
        cur.write_text("\n".join(f"C{i}" for i in range(121)) + "\n", encoding="utf-8")
        self.assertEqual(_check(run_lint(str(v2), today_str="2026-12-26")[0], "projects.current")["status"], WARN)
        cur.write_bytes(b"c" * 16384)
        self.assertEqual(_check(run_lint(str(v2), today_str="2026-12-26")[0], "projects.current")["status"], PASS)
        cur.write_bytes(b"c" * 16385)
        self.assertEqual(_check(run_lint(str(v2), today_str="2026-12-26")[0], "projects.current")["status"], WARN)

        # Classic layout works; dual-root & mismatch fail
        classic = self.work / "classic-vault"
        (classic / "10-项目/demo").mkdir(parents=True)
        (classic / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")
        (classic / "AI-POLICY.md").write_text("# AI-POLICY\n", encoding="utf-8")
        (classic / "AI-INDEX.md").write_text("- [demo](10-项目/demo/README.md)\n", encoding="utf-8")
        (classic / "10-项目/demo/README.md").write_text("# demo\n", encoding="utf-8")
        (classic / "10-项目/demo/CURRENT.md").write_text("# cur\n", encoding="utf-8")
        (classic / "10-项目/demo/DECISIONS.md").write_text("# dec\n", encoding="utf-8")
        rp_cl, cp_cl = run_lint(str(classic), today_str="2026-12-26")
        self.assertEqual(cp_cl, 0, rp_cl)
        self.assertEqual(rp_cl["layout"], "classic")

        # Mismatch layout param fails
        rp_mm, cp_mm = run_lint(str(classic), requested_layout="v2", today_str="2026-12-26")
        self.assertEqual(cp_mm, 2)
        self.assertEqual(rp_mm["status"], FAIL)

        # Dual root fails
        (v2 / "projects").mkdir()
        rp_dr, cp_dr = run_lint(str(v2), today_str="2026-12-26")
        self.assertEqual(cp_dr, 2)
        self.assertEqual(rp_dr["status"], FAIL)

    def test_a08_frozen_zero_read_and_b09_dynamic_registry_unregistered_and_versions(self) -> None:
        v = self.work / "reg-vault"
        _build_v2_vault(v)
        # Add active single-page, frozen single-page, frozen split, and unregistered dir
        (v / "02-Projects-项目/solo.md").write_text("# Solo\n", encoding="utf-8")
        (v / "02-Projects-项目/f-single.md").write_text("FROZEN_SINGLE_SENTINEL\n", encoding="utf-8")
        (v / "02-Projects-项目/f-split").mkdir()
        (v / "02-Projects-项目/f-split/README.md").write_text("FROZEN_SPLIT_SENTINEL\n", encoding="utf-8")
        (v / "02-Projects-项目/unreg-dir").mkdir()
        (v / "02-Projects-项目/unreg-dir/secret.md").write_text("UNREG_SENTINEL\n", encoding="utf-8")
        (v / "AI-INDEX.md").write_text(
            "| Alpha | 拆分 | [README](02-Projects-项目/alpha/README.md) | [CURRENT](02-Projects-项目/alpha/CURRENT.md) |\n"
            "| Solo | 单页 | [solo](02-Projects-项目/solo.md) | 同左 |\n"
            "## 冻结项目\n"
            "- [f-single](02-Projects-项目/f-single.md)\n"
            "- [f-split](02-Projects-项目/f-split/README.md)\n",
            encoding="utf-8",
        )

        orig_read = lint_mod.read_restricted_bytes
        reads: list[str] = []

        def _spy_read(root_p: Path, rel_p: str, **kwargs: object):
            reads.append(rel_p)
            return orig_read(root_p, rel_p, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(lint_mod, "read_restricted_bytes", side_effect=_spy_read):
            rep, code = run_lint(str(v), today_str="2026-12-26")
        self.assertEqual(code, 1, rep)
        reg = _check(rep, "projects.registry")
        self.assertEqual(reg["status"], WARN)
        self.assertEqual(reg["reason"], "UNREGISTERED_PROJECT_ENTRY")
        self.assertEqual(reg["counts"]["frozen"], 2)  # type: ignore[index]
        self.assertEqual(reg["counts"]["unregistered"], 1)  # type: ignore[index]
        self.assertFalse(any("f-single" in r or "f-split" in r or "unreg-dir" in r for r in reads), reads)

        # Duplicate equivalent versions in active project -> WARN AMBIGUOUS_VERSION_FAMILY
        (v / "02-Projects-项目/alpha/doc-v2.0.md").write_text("v2\n", encoding="utf-8")
        (v / "02-Projects-项目/alpha/doc-v02.0.md").write_text("v02\n", encoding="utf-8")
        rep_dup, code_dup = run_lint(str(v), today_str="2026-12-26")
        self.assertEqual(code_dup, 1)
        self.assertEqual(_check(rep_dup, "projects.registry")["reason"], "AMBIGUOUS_VERSION_FAMILY")

    def test_b07_baseline_exact_match_stale_missing_and_c02_ambiguous_wikilink(self) -> None:
        v = self.work / "link-vault"
        _build_v2_vault(v)
        (v / "02-Projects-项目/alpha/docs/a").mkdir(parents=True)
        (v / "02-Projects-项目/alpha/docs/b").mkdir(parents=True)
        (v / "02-Projects-项目/alpha/docs/a/dup.md").write_text("a\n", encoding="utf-8")
        (v / "02-Projects-项目/alpha/docs/b/dup.md").write_text("b\n", encoding="utf-8")
        (v / "02-Projects-项目/alpha/CURRENT.md").write_text(
            "# Alpha\n[hist](old-missing.md)\n[[dup]]\n",
            encoding="utf-8",
        )

        # Without baseline: broken link fails
        rep_nob, code_nob = run_lint(str(v), today_str="2026-12-26")
        self.assertEqual(code_nob, 2)
        self.assertEqual(_check(rep_nob, "projects.links")["reason"], "BROKEN_LINK")

        # Missing baseline file -> WARN (but broken link still FAIL)
        missing_bl = self.work / "no-baseline.json"
        rep_mbl, code_mbl = run_lint(str(v), baseline_path=str(missing_bl), today_str="2026-12-26")
        self.assertEqual(code_mbl, 2)
        self.assertEqual(_check(rep_mbl, "projects.links")["reason"], "BROKEN_LINK")

        # Exact baseline exempts old-missing.md, leaving ambiguous wikilink WARN
        bl = self.work / "baseline.json"
        bl_content = json.dumps(
            {
                "entries": [
                    {
                        "source": "02-Projects-项目/alpha/CURRENT.md",
                        "target": "old-missing.md",
                        "issue_type": "BROKEN_LINK",
                        "approved_by": "D-TEST",
                    }
                ]
            },
            ensure_ascii=False,
        )
        bl.write_text(bl_content, encoding="utf-8")
        rep_bl, code_bl = run_lint(str(v), baseline_path=str(bl), today_str="2026-12-26")
        self.assertEqual(code_bl, 1, rep_bl)
        l_chk = _check(rep_bl, "projects.links")
        self.assertEqual(l_chk["status"], WARN)
        self.assertEqual(l_chk["reason"], "AMBIGUOUS_WIKILINK")
        self.assertEqual(l_chk["counts"]["broken_exempted"], 1)  # type: ignore[index]
        self.assertEqual(bl.read_text(encoding="utf-8"), bl_content)

        # Fix old-missing.md and drop [[dup]] -> STALE_BASELINE_ENTRY WARN, baseline untouched
        (v / "02-Projects-项目/alpha/old-missing.md").write_text("fixed\n", encoding="utf-8")
        (v / "02-Projects-项目/alpha/CURRENT.md").write_text("# Alpha\n[hist](old-missing.md)\n", encoding="utf-8")
        rep_st, code_st = run_lint(str(v), baseline_path=str(bl), today_str="2026-12-26")
        self.assertEqual(code_st, 1)
        self.assertEqual(_check(rep_st, "projects.links")["reason"], "STALE_BASELINE_ENTRY")
        self.assertEqual(bl.read_text(encoding="utf-8"), bl_content)

        # Path escape is NEVER exempted by baseline
        (v / "02-Projects-项目/alpha/CURRENT.md").write_text("[esc](../../../outside.md)\n", encoding="utf-8")
        rep_esc, code_esc = run_lint(str(v), baseline_path=str(bl), today_str="2026-12-26")
        self.assertEqual(code_esc, 2)
        self.assertEqual(_check(rep_esc, "projects.links")["reason"], "PATH_ESCAPE")

    def test_b03_release_chain_three_formats_three_hops_same_batch_and_all_rejections(self) -> None:
        v = self.work / "rel-vault"
        _build_v2_vault(v)
        pdir = v / "02-Projects-项目/alpha"
        # Create dummy historical files to spy-assert ZERO body reads
        for name in ("spec-v1.0.md", "spec-v1.1.md", "spec-v1.2.md", "spec-v1.3.md", "guide-v1.0.md", "guide-v1.1.md"):
            (pdir / name).write_text(f"HIST_BODY_{name}\n", encoding="utf-8")
        (pdir / "CURRENT.md").write_text(
            "**现行依据｜Alpha。** [spec v1.3](spec-v1.3.md) · [guide v1.1](guide-v1.1.md) · [批准](DECISIONS.md)\n",
            encoding="utf-8",
        )
        # 3 formats, 3 hops on spec, same batch B-SHARED across two distinct families -> PASS
        (pdir / "DECISIONS.md").write_text(
            "- G1通用发布｜B-1｜2026-10-01｜spec-v1.1.md｜spec-v1.0.md｜完整接替\n"
            "- 正式发布｜B-2｜2026-10-02｜spec-v1.2.md｜spec-v1.1.md｜完整接替\n"
            "- FORMAL_RELEASE | B-SHARED | 2026-10-03 | spec-v1.3.md | spec-v1.2.md | FULL_REPLACEMENT\n"
            "- FORMAL_RELEASE | B-SHARED | 2026-10-03 | guide-v1.1.md | guide-v1.0.md | FULL_REPLACEMENT\n",
            encoding="utf-8",
        )

        orig_read = lint_mod.read_restricted_bytes
        reads: list[str] = []

        def _spy_read(root_p: Path, rel_p: str, **kwargs: object):
            reads.append(rel_p)
            return orig_read(root_p, rel_p, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(lint_mod, "read_restricted_bytes", side_effect=_spy_read):
            rep, code = run_lint(str(v), today_str="2026-12-26")
        self.assertEqual(code, 0, rep)
        rc = _check(rep, "releases.chain")
        self.assertEqual(rc["status"], PASS)
        self.assertEqual(rc["counts"]["families_passed"], 2)  # type: ignore[index]
        self.assertFalse(any("spec-v1." in r or "guide-v1." in r for r in reads), reads)

        # Rejection cases: every failure MUST have FAIL status on the failed family
        bad_cases = [
            ("gap", "- 正式发布｜B1｜2026-10-01｜spec-v1.1.md｜spec-v1.0.md｜完整接替\n- 正式发布｜B2｜2026-10-02｜spec-v1.3.md｜spec-v1.2.md｜完整接替\n"),
            ("fork", "- 正式发布｜B1｜2026-10-01｜spec-v1.1.md｜spec-v1.0.md｜完整接替\n- 正式发布｜B2｜2026-10-02｜spec-v1.2.md｜spec-v1.0.md｜完整接替\n"),
            ("same-family-batch", "- 正式发布｜B1｜2026-10-01｜spec-v1.1.md｜spec-v1.0.md｜完整接替\n- 正式发布｜B1｜2026-10-02｜spec-v1.2.md｜spec-v1.1.md｜完整接替\n"),
            ("rev-date", "- 正式发布｜B1｜2026-10-05｜spec-v1.1.md｜spec-v1.0.md｜完整接替\n- 正式发布｜B2｜2026-10-02｜spec-v1.2.md｜spec-v1.1.md｜完整接替\n"),
            ("future-date", "- 正式发布｜B1｜2027-01-01｜spec-v1.1.md｜spec-v1.0.md｜完整接替\n"),
            ("stale-ptr", "- 正式发布｜B1｜2026-10-01｜spec-v1.3.md｜spec-v1.2.md｜完整接替\n- 正式发布｜B2｜2026-10-02｜spec-v1.4.md｜spec-v1.3.md｜完整接替\n"),
            ("escape", "- 正式发布｜B1｜2026-10-01｜../spec-v1.1.md｜spec-v1.0.md｜完整接替\n"),
        ]
        for label, dec_body in bad_cases:
            (pdir / "DECISIONS.md").write_text(dec_body, encoding="utf-8")
            rp, cp = run_lint(str(v), today_str="2026-12-26")
            self.assertEqual(cp, 2, (label, rp))
            chk = _check(rp, "releases.chain")
            self.assertEqual(chk["status"], FAIL, label)
            self.assertGreaterEqual(chk["counts"]["families_failed"], 1, label)  # type: ignore[index]

    def test_b08_temp_cards_29_30_31_limit_12_notices_and_zero_card_body_reads(self) -> None:
        v = self.work / "tc-vault"
        _build_v2_vault(v)
        pdir = v / "02-Projects-项目/alpha"
        (pdir / "old-card.md").write_text("TEMP_CARD_OLD_SENTINEL\n", encoding="utf-8")
        (pdir / "new-card.md").write_text("TEMP_CARD_NEW_SENTINEL\n", encoding="utf-8")

        # No declaration -> NOT_CONFIGURED
        self.assertEqual(_check(run_lint(str(v), today_str="2026-12-26")[0], "temp_cards.due")["status"], NOT_CONFIGURED)

        # >12 receipts -> FAIL (never silently truncated)
        (pdir / "README.md").write_text(
            "\n".join(f"- 临时卡回执｜r{i}.md" for i in range(13)) + "\n",
            encoding="utf-8",
        )
        rp_13, cp_13 = run_lint(str(v), today_str="2026-12-26")
        self.assertEqual(cp_13, 2)
        self.assertEqual(_check(rp_13, "temp_cards.due")["status"], FAIL)

        # 29/30/31 days + delivered suppression + failed still warns + zero card body reads
        (pdir / "receipts").mkdir(exist_ok=True)
        (pdir / "README.md").write_text("- 临时卡回执｜receipts/receipt.md\n", encoding="utf-8")
        orig_read = lint_mod.read_restricted_bytes
        reads: list[str] = []

        def _spy_read(root_p: Path, rel_p: str, **kwargs: object):
            reads.append(rel_p)
            return orig_read(root_p, rel_p, **kwargs)  # type: ignore[arg-type]

        for days, notice_line, exp_status, exp_code in (
            (29, "", PASS, 0),
            (30, "", WARN, 1),
            (31, "", WARN, 1),
            (31, "- 临时卡通知｜已送达｜old-card.md\n", PASS, 0),
            (31, "- 临时卡通知｜已失败｜old-card.md\n", WARN, 1),
        ):
            dt_s = (datetime(2026, 12, 26).date() - timedelta(days=days)).isoformat()
            (pdir / "receipts/receipt.md").write_text(
                f"- 临时卡接替｜接替日｜{dt_s}｜old-card.md｜new-card.md\n" + notice_line,
                encoding="utf-8",
            )
            reads.clear()
            with mock.patch.object(lint_mod, "read_restricted_bytes", side_effect=_spy_read):
                rp, cp = run_lint(str(v), today_str="2026-12-26")
            self.assertEqual(cp, exp_code, (days, notice_line, rp))
            tc = _check(rp, "temp_cards.due")
            self.assertEqual(tc["status"], exp_status, (days, notice_line, tc))
            self.assertFalse(tc["counts"]["can_move"])  # type: ignore[index]
            self.assertFalse(any("old-card.md" in r or "new-card.md" in r for r in reads), reads)

        # Cycle & reversed date -> FAIL
        (pdir / "receipts/receipt.md").write_text(
            "- 临时卡接替｜接替日｜2026-11-01｜old-card.md｜new-card.md\n"
            "- 临时卡接替｜接替日｜2026-10-01｜new-card.md｜old-card.md\n",
            encoding="utf-8",
        )
        self.assertEqual(_check(run_lint(str(v), today_str="2026-12-26")[0], "temp_cards.due")["status"], FAIL)

    def test_c04_candidates_seven_states_pending_metadata_aging_and_v2_stray(self) -> None:
        v = self.work / "cand-vault"
        _build_v2_vault(v)
        cdir = v / "03-Inbox-收件箱/Candidates-候选"
        pdir = v / "03-Inbox-收件箱/Pending-待确认"

        # All 7 valid states (fresh pending + 3 nominations + 3 compatible) -> PASS
        states_dates = [
            ("c-pending.json", {"id": "cand-1", "status": "pending", "created_at": "2026-12-20T00:00:00Z", "content": "SECRET_C1"}),
            ("c-approved.json", {"id": "cand-2", "status": "approved", "created_at": "2026-01-01T00:00:00Z"}),
            ("c-needs.json", {"id": "cand-3", "status": "needs_source", "created_at": "2026-01-01T00:00:00Z"}),
            ("c-dup.json", {"id": "cand-4", "status": "duplicate", "created_at": "2026-01-01T00:00:00Z"}),
            ("c-merged.json", {"id": "cand-5", "status": "merged", "created_at": "2026-01-01T00:00:00Z"}),
            ("c-rej.json", {"id": "cand-6", "status": "rejected", "created_at": "2026-01-01T00:00:00Z"}),
            ("c-arch.json", {"id": "cand-7", "status": "archived", "created_at": "2026-01-01T00:00:00Z"}),
        ]
        for fname, obj in states_dates:
            (cdir / fname).write_text(json.dumps(obj), encoding="utf-8")

        pend_file = pdir / "item.md"
        pend_file.write_text("PENDING_SECRET_BODY_112233\n", encoding="utf-8")

        rp, cp = run_lint(str(v), today_str="2026-12-26")
        self.assertEqual(cp, 0, rp)
        ic = _check(rp, "inbox.candidates")
        self.assertEqual(ic["status"], PASS)
        self.assertEqual(ic["counts"]["archive_nominations"], 3)  # type: ignore[index]
        self.assertEqual(ic["counts"]["compatible_states"], 3)  # type: ignore[index]
        self.assertEqual(ic["counts"]["pending_total"], 1)  # type: ignore[index]
        self.assertFalse(ic["counts"]["pending_body_read"])  # type: ignore[index]
        self.assertNotIn("SECRET_C1", json.dumps(rp))
        self.assertNotIn("PENDING_SECRET_BODY_112233", json.dumps(rp))

        # Stale pending (>30d) -> WARN STALE_CANDIDATE
        (cdir / "c-pending.json").write_text(
            json.dumps({"id": "cand-1", "status": "pending", "created_at": "2026-11-01T00:00:00Z"}),
            encoding="utf-8",
        )
        self.assertEqual(_check(run_lint(str(v), today_str="2026-12-26")[0], "inbox.candidates")["reason"], "STALE_CANDIDATE")

        # Stray file in V2 inbox root -> WARN INBOX_ROOT_STRAY_FILE
        (cdir / "c-pending.json").write_text(
            json.dumps({"id": "cand-1", "status": "pending", "created_at": "2026-12-20T00:00:00Z"}),
            encoding="utf-8",
        )
        stray = v / "03-Inbox-收件箱/stray.md"
        stray.write_text("stray\n", encoding="utf-8")
        self.assertEqual(_check(run_lint(str(v), today_str="2026-12-26")[0], "inbox.candidates")["reason"], "INBOX_ROOT_STRAY_FILE")
        stray.unlink()

        # Bad JSON / non-object / unknown status -> WARN INVALID_CANDIDATE_JSON
        for bad_raw in ("{broken", "[]", json.dumps({"id": "cand-9", "status": "weird", "created_at": "2026-12-20T00:00:00Z"})):
            (cdir / "bad.json").write_text(bad_raw, encoding="utf-8")
            self.assertEqual(_check(run_lint(str(v), today_str="2026-12-26")[0], "inbox.candidates")["reason"], "INVALID_CANDIDATE_JSON")

    def test_c03_atomic_report_verification_receipt_promotion_and_exit_codes(self) -> None:
        v = self.work / "rep-vault"
        _build_v2_vault(v)

        # Invalid run-id returns exit 2 and writes NO report
        bad_out = self.work / "no-write.json"
        rp_arg, cp_arg = run_lint(str(v), run_id="bad id with spaces", json_out=str(bad_out))
        self.assertEqual(cp_arg, 2)
        self.assertFalse(bad_out.exists())
        self.assertEqual(rp_arg["reason"], "INVALID_RUN_ID")

        # Valid PASS staged report -> promote updates both latest & last_pass
        t0 = datetime.now(timezone.utc) - timedelta(seconds=2)
        staged1 = self.work / "staged-1.json"
        active = self.work / "active.json"
        receipt_p = self.work / "receipt.json"
        r1, c1 = run_lint(str(v), json_out=str(staged1), run_id="run-001", today_str="2026-12-26")
        t1 = datetime.now(timezone.utc) + timedelta(seconds=2)
        self.assertEqual(c1, 0)
        rec1, pc1 = promote_lint_report(
            staged1, active, receipt_p,
            expected_run_id="run-001", expected_exit_code=0,
            started_at=t0, completed_at=t1,
        )
        self.assertEqual(pc1, 0)
        self.assertEqual(rec1["runId"], "run-001")
        self.assertEqual(rec1["lintRunId"], "run-001")
        self.assertEqual(rec1["report_sha256"], r1["report_sha256"])
        self.assertEqual(rec1["last_pass"]["run_id"], "run-001")  # type: ignore[index]

        # Reject fake exit code 0, wrong run_id, version drift, tampered report
        for kwargs, exp_reason in (
            ({"expected_run_id": "other", "expected_exit_code": 0}, "REPORT_RUN_ID_MISMATCH"),
            ({"expected_run_id": "run-001", "expected_exit_code": 1}, "REPORT_EXIT_CODE_MISMATCH"),
            ({"expected_run_id": "run-001", "expected_exit_code": 0, "expected_helper_version": "9.9.9"}, "REPORT_HELPER_VERSION_DRIFT"),
        ):
            _v_obj, v_err = verify_lint_report(staged1, **kwargs)
            self.assertEqual(v_err, exp_reason)

        tampered = self.work / "tampered.json"
        tampered_obj = json.loads(staged1.read_text(encoding="utf-8"))
        tampered_obj["run_id"] = "run-001-tamp"
        tampered_obj["warn_count"] = 99
        tampered.write_text(json.dumps(tampered_obj), encoding="utf-8")
        p_tamp, c_tamp = promote_lint_report(
            tampered, active, receipt_p,
            expected_run_id="run-001-tamp", expected_exit_code=0,
            started_at=t0, completed_at=t1, previous_receipt=rec1,
        )
        self.assertEqual(c_tamp, 1)
        self.assertEqual(p_tamp["status"], UNKNOWN)
        self.assertFalse(p_tamp["promoted"])
        self.assertEqual(json.loads(active.read_text(encoding="utf-8"))["run_id"], "run-001")

        # WARN run promotes latest while preserving previous last_pass
        (v / "01-Profile-个人档案/USER.md").unlink()
        t2 = datetime.now(timezone.utc) - timedelta(seconds=2)
        staged2 = self.work / "staged-2.json"
        r2, c2 = run_lint(str(v), json_out=str(staged2), run_id="run-002", today_str="2026-12-26")
        t3 = datetime.now(timezone.utc) + timedelta(seconds=2)
        self.assertEqual(c2, 1)
        rec2, pc2 = promote_lint_report(
            staged2, active, receipt_p,
            expected_run_id="run-002", expected_exit_code=1,
            started_at=t2, completed_at=t3, previous_receipt=rec1,
        )
        self.assertEqual(pc2, 1)
        self.assertEqual(rec2["latest"]["run_id"], "run-002")  # type: ignore[index]
        self.assertEqual(rec2["latest"]["report_sha256"], r2["report_sha256"])  # type: ignore[index]
        self.assertEqual(rec2["last_pass"]["run_id"], "run-001")  # type: ignore[index]
        self.assertEqual(compute_report_sha256(r2), r2["report_sha256"])

    def test_p3_review_items_1_to_8_counterexamples(self) -> None:
        import builtins

        # --- §3.1: Root/output isolation & conflict prevention ---
        idx_miss = self.work / "no-index-vault"
        (idx_miss / "projects").mkdir(parents=True)
        precious = idx_miss / "precious.md"
        precious_bytes = b"KEEP_PRECIOUS_BYTES_12345\n"
        precious.write_bytes(precious_bytes)
        rp_in, cp_in = run_lint(str(idx_miss), json_out=str(precious), run_id="r1-in")
        self.assertEqual(cp_in, 2)
        self.assertEqual(rp_in["reason"], "UNSAFE_OUTPUT_PATH")
        self.assertEqual(precious.read_bytes(), precious_bytes)

        # Missing index WITH legal external json_out still writes early-stop FAIL report
        ext_fail_out = self.work / "ext-early-fail.json"
        rp_ef, cp_ef = run_lint(str(idx_miss), json_out=str(ext_fail_out), run_id="r1-ext")
        self.assertEqual(cp_ef, 2)
        self.assertEqual(rp_ef["status"], FAIL)
        self.assertTrue(ext_fail_out.exists())
        _vef, ef_err = verify_lint_report(ext_fail_out, expected_run_id="r1-ext", expected_exit_code=2)
        self.assertIsNone(ef_err, ef_err)

        # Invalid root writes NO report
        bad_root_out = self.work / "bad-root-out.json"
        rp_br, cp_br = run_lint(str(self.work / "does-not-exist"), json_out=str(bad_root_out), run_id="r1-br")
        self.assertEqual(cp_br, 2)
        self.assertFalse(bad_root_out.exists())

        # Mixed root with in-vault output does NOT overwrite precious.md
        mixed = self.work / "mixed-vault"
        (mixed / "projects").mkdir(parents=True)
        (mixed / "02-Projects-项目").mkdir(parents=True)
        m_prec = mixed / "precious.md"
        m_prec.write_bytes(precious_bytes)
        rp_mx, cp_mx = run_lint(str(mixed), json_out=str(m_prec), run_id="r1-mx")
        self.assertEqual(cp_mx, 2)
        self.assertEqual(m_prec.read_bytes(), precious_bytes)

        # Same external file passed as both baseline and json_out MUST be rejected intact
        v = self.work / "r3-v2"
        _build_v2_vault(v)
        same_bl = self.work / "same-bl.json"
        same_bl_bytes = json.dumps({"entries": []}, ensure_ascii=False).encode("utf-8")
        same_bl.write_bytes(same_bl_bytes)
        rp_same, cp_same = run_lint(str(v), baseline_path=str(same_bl), json_out=str(same_bl), run_id="r1-same")
        self.assertEqual(cp_same, 2)
        self.assertEqual(rp_same["reason"], "BASELINE_OUTPUT_CONFLICT")
        self.assertEqual(same_bl.read_bytes(), same_bl_bytes)

        # promote_lint_report rejects path collisions
        coll_p = self.work / "coll.json"
        t0 = datetime.now(timezone.utc) - timedelta(seconds=1)
        t1 = datetime.now(timezone.utc) + timedelta(seconds=1)
        p_col, c_col = promote_lint_report(
            coll_p, coll_p, self.work / "rec-col.json",
            expected_run_id="r1-col", expected_exit_code=0, started_at=t0, completed_at=t1,
        )
        self.assertEqual(c_col, 2)
        self.assertEqual(p_col["reason"], "PROMOTE_PATH_CONFLICT")

        # --- §3.2: Zero body read bypass prevention (real open / read_bytes interception) ---
        opened_targets: list[str] = []
        orig_read_bytes = Path.read_bytes
        orig_open = builtins.open

        def _spy_read_bytes(self_p: Path) -> bytes:
            opened_targets.append(str(self_p))
            return orig_read_bytes(self_p)

        def _spy_open(file, *args, **kwargs):
            opened_targets.append(str(file))
            return orig_open(file, *args, **kwargs)

        user_md = v / "01-Profile-个人档案/USER.md"
        with mock.patch.object(Path, "read_bytes", _spy_read_bytes), mock.patch.object(builtins, "open", _spy_open):
            rp_bu, cp_bu = run_lint(str(v), baseline_path=str(user_md), today_str="2026-12-26")
        self.assertEqual(cp_bu, 2)
        self.assertEqual(_check(rp_bu, "projects.links")["reason"], "UNSAFE_BASELINE_PATH")
        self.assertFalse(any("USER.md" in t for t in opened_targets), opened_targets)

        # Temp-card receipt bypass in BOTH declaration orders + plain prose receipt
        pdir = v / "02-Projects-项目/alpha"
        (pdir / "receipts").mkdir(exist_ok=True)
        (pdir / "old-card.md").write_text("OLD_CARD_SECRET\n", encoding="utf-8")
        (pdir / "new-card.md").write_text("NEW_CARD_SECRET\n", encoding="utf-8")
        (pdir / "receipts/receipt.md").write_text(
            "- 临时卡接替｜接替日｜2026-11-01｜old-card.md｜new-card.md\n",
            encoding="utf-8",
        )
        for decl in (
            "- 临时卡回执｜receipts/receipt.md\n- 临时卡回执｜old-card.md\n",
            "- 临时卡回执｜old-card.md\n- 临时卡回执｜receipts/receipt.md\n",
        ):
            (pdir / "README.md").write_text(decl, encoding="utf-8")
            opened_targets.clear()
            with mock.patch.object(Path, "read_bytes", _spy_read_bytes), mock.patch.object(builtins, "open", _spy_open):
                rp_tc, cp_tc = run_lint(str(v), today_str="2026-12-26")
            self.assertEqual(cp_tc, 2, decl)
            self.assertEqual(_check(rp_tc, "temp_cards.due")["status"], FAIL, decl)
            self.assertFalse(any("old-card.md" in t for t in opened_targets), opened_targets)

        # Plain prose receipt with zero temp-card records -> FAIL EMPTY_OR_UNRECOGNIZED_RECEIPT
        (pdir / "README.md").write_text("- 临时卡回执｜receipts/receipt.md\n", encoding="utf-8")
        (pdir / "receipts/receipt.md").write_text("# 普通笔记\n无任何接替行。\n", encoding="utf-8")
        rp_empty, cp_empty = run_lint(str(v), today_str="2026-12-26")
        self.assertEqual(cp_empty, 2)
        tc_emp = _check(rp_empty, "temp_cards.due")
        self.assertEqual(tc_emp["status"], FAIL)
        self.assertTrue(any(it["reason"] == "EMPTY_OR_UNRECOGNIZED_RECEIPT" for it in tc_emp["issues"]))  # type: ignore[index]
        (pdir / "README.md").write_text("# Alpha\n[CURRENT](CURRENT.md)\n", encoding="utf-8")

        # --- §3.3: Promotion rollback, third-party protection, and on-disk last_pass ---
        s_old = self.work / "p3-old.json"
        s_new = self.work / "p3-new.json"
        s_warn = self.work / "p3-warn.json"
        active_p = self.work / "p3-active.json"
        rec_p = self.work / "p3-receipt.json"
        tw0 = datetime.now(timezone.utc) - timedelta(seconds=2)
        r_old, c_old = run_lint(str(v), json_out=str(s_old), run_id="p3-old", today_str="2026-12-26")
        self.assertEqual(c_old, 0)
        tw1 = datetime.now(timezone.utc) + timedelta(seconds=2)
        rec_old, pc_old = promote_lint_report(
            s_old, active_p, rec_p, expected_run_id="p3-old", expected_exit_code=0, started_at=tw0, completed_at=tw1
        )
        self.assertEqual(pc_old, 0)
        old_active_bytes = active_p.read_bytes()

        # Receipt write failure rolls back active_p to p3-old
        r_new, _ = run_lint(str(v), json_out=str(s_new), run_id="p3-new", today_str="2026-12-26")
        with mock.patch.object(
            lint_mod,
            "_atomic_write_json",
            return_value=(False, "INJECTED_RECEIPT_FAIL", False, b"", None),
        ):
            p_rf, c_rf = promote_lint_report(
                s_new, active_p, rec_p,
                expected_run_id="p3-new", expected_exit_code=0,
                started_at=tw0, completed_at=datetime.now(timezone.utc) + timedelta(seconds=2),
            )
        self.assertEqual(c_rf, 1)
        self.assertFalse(p_rf["promoted"])
        self.assertTrue(p_rf["previous_preserved"])
        self.assertEqual(active_p.read_bytes(), old_active_bytes)
        self.assertEqual(json.loads(rec_p.read_text(encoding="utf-8"))["runId"], "p3-old")

        # Duplicate run_id rejected
        p_dup, c_dup = promote_lint_report(
            s_old, active_p, rec_p, expected_run_id="p3-old", expected_exit_code=0, started_at=tw0, completed_at=tw1
        )
        self.assertEqual(c_dup, 2)
        self.assertEqual(p_dup["reason"], "DUPLICATE_RUN_ID")

        # Third-party modification during rollback MUST NOT be overwritten
        orig_ver = lint_mod.verify_lint_report
        ver_calls = {"n": 0}

        def _tp_edit_on_second(path: Path, **kwargs):
            ver_calls["n"] += 1
            if ver_calls["n"] == 2:
                path.write_bytes(b'{"third_party":true}\n')
                return None, "SIMULATED_VERIFY_FAIL"
            return orig_ver(path, **kwargs)

        with mock.patch.object(lint_mod, "verify_lint_report", side_effect=_tp_edit_on_second):
            p_tp, c_tp = promote_lint_report(
                s_new, active_p, rec_p,
                expected_run_id="p3-new", expected_exit_code=0,
                started_at=tw0, completed_at=datetime.now(timezone.utc) + timedelta(seconds=2),
            )
        self.assertEqual(c_tp, 1)
        self.assertFalse(p_tp["previous_preserved"])
        self.assertTrue(p_tp["third_party_modified"])
        self.assertEqual(active_p.read_bytes(), b'{"third_party":true}\n')
        # Restore active_p to p3-old for subsequent WARN test
        active_p.write_bytes(old_active_bytes)

        # WARN run WITHOUT passing previous_receipt preserves on-disk last_pass (p3-old)
        (v / "01-Profile-个人档案/USER.md").unlink()
        tw_w0 = datetime.now(timezone.utc) - timedelta(seconds=1)
        r_warn, c_warn = run_lint(str(v), json_out=str(s_warn), run_id="p3-warn", today_str="2026-12-26")
        self.assertEqual(c_warn, 1)
        rec_w, pc_w = promote_lint_report(
            s_warn, active_p, rec_p,
            expected_run_id="p3-warn", expected_exit_code=1,
            started_at=tw_w0, completed_at=datetime.now(timezone.utc) + timedelta(seconds=2),
            previous_receipt=None,
        )
        self.assertEqual(pc_w, 1)
        self.assertEqual(rec_w["latest"]["run_id"], "p3-warn")  # type: ignore[index]
        self.assertEqual(rec_w["last_pass"]["run_id"], "p3-old")  # type: ignore[index]
        (v / "01-Profile-个人档案/USER.md").write_text("ok\n", encoding="utf-8")

        # --- §3.4: Strict report structure & completeness verification ---
        def _write_tampered(name: str, mutate_fn) -> Path:
            obj = json.loads(s_old.read_text(encoding="utf-8"))
            mutate_fn(obj)
            obj["report_sha256"] = compute_report_sha256(obj)
            tp = self.work / f"tamp-{name}.json"
            tp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
            return tp

        bad_bogus = _write_tampered("bogus", lambda o: o.update({
            "checks": [{"id": "bogus", "status": PASS, "reason": "OK", "counts": {}}],
            "warn_count": 0, "fail_count": 0, "unknown_count": 0, "not_configured_count": 0,
            "status": PASS, "exit_code": 0,
        }))
        self.assertEqual(verify_lint_report(bad_bogus, expected_run_id="p3-old", expected_exit_code=0)[1], "REPORT_CHECKS_UNKNOWN_ID")

        bad_missing = _write_tampered("missing", lambda o: o.update({
            "checks": [c for c in o["checks"] if c["id"] != "temp_cards.due"],
            "not_configured_count": sum(1 for c in o["checks"] if c["id"] != "temp_cards.due" and c["status"] == NOT_CONFIGURED),
        }))
        self.assertEqual(verify_lint_report(bad_missing, expected_run_id="p3-old", expected_exit_code=0)[1], "REPORT_CHECKS_INCOMPLETE_OR_UNKNOWN")

        bad_order = _write_tampered("order", lambda o: o.update({"checks": list(reversed(o["checks"]))}))
        self.assertEqual(verify_lint_report(bad_order, expected_run_id="p3-old", expected_exit_code=0)[1], "REPORT_CHECKS_OUT_OF_ORDER")

        bad_nan = self.work / "tamp-nan.json"
        bad_nan.write_text(s_old.read_text(encoding="utf-8").replace('"warn_count": 0', '"warn_count": NaN'), encoding="utf-8")
        self.assertEqual(verify_lint_report(bad_nan, expected_run_id="p3-old", expected_exit_code=0)[1], "REPORT_CORRUPT")

        # --- §3.5: B03 release chain requires active pointer binding ---
        (pdir / "DECISIONS.md").write_text(
            "- 正式发布｜B1｜2026-10-01｜spec-v2.0.md｜spec-v1.0.md｜完整接替\n",
            encoding="utf-8",
        )
        (pdir / "CURRENT.md").write_text("# No active pointer row\n", encoding="utf-8")
        rp_np, cp_np = run_lint(str(v), today_str="2026-12-26")
        self.assertEqual(cp_np, 2)
        rc_np = _check(rp_np, "releases.chain")
        self.assertEqual(rc_np["status"], FAIL)
        self.assertIn("ACTIVE_POINTER_MISSING", rc_np["families"][0]["reasons"])  # type: ignore[index]

        # Duplicate active pointer rows fail all families in project
        (pdir / "CURRENT.md").write_text(
            "**现行依据｜A。** [s](spec-v2.0.md)\n**现行依据｜B。** [s](spec-v2.0.md)\n",
            encoding="utf-8",
        )
        rp_dp, cp_dp = run_lint(str(v), today_str="2026-12-26")
        self.assertEqual(cp_dp, 2)
        self.assertEqual(_check(rp_dp, "releases.chain")["counts"]["families_passed"], 0)  # type: ignore[index]
        (pdir / "DECISIONS.md").write_text("# Dec\n", encoding="utf-8")

        # --- §3.6: B07 unsafe/hardlink wikilink never exempted + bad issue_type no TypeError ---
        (pdir / "CURRENT.md").write_text("# Alpha\n[[docs/hl]]\n", encoding="utf-8")
        (pdir / "docs").mkdir(exist_ok=True)
        hl_src = pdir / "docs/hl.md"
        hl_src.write_text("hardlink body\n", encoding="utf-8")
        hl_twin = pdir / "docs/hl-twin.md"
        os.link(hl_src, hl_twin)
        self.addCleanup(lambda: hl_twin.unlink() if hl_twin.exists() else None)
        bl_hl = self.work / "bl-hl.json"
        bl_hl.write_text(json.dumps({
            "entries": [{
                "source": "02-Projects-项目/alpha/CURRENT.md",
                "target": "docs/hl",
                "issue_type": "BROKEN_LINK",
                "approved_by": "D-TEST",
            }]
        }), encoding="utf-8")
        rp_hl, cp_hl = run_lint(str(v), baseline_path=str(bl_hl), today_str="2026-12-26")
        self.assertEqual(cp_hl, 2)
        lc_hl = _check(rp_hl, "projects.links")
        self.assertEqual(lc_hl["reason"], "UNSAFE_LINK_DETECTED")
        self.assertEqual(lc_hl["counts"]["broken_exempted"], 0)  # type: ignore[index]
        hl_twin.unlink()

        # Baseline with array issue_type returns FAIL INVALID_BASELINE_FILE (no TypeError)
        bl_bad_t = self.work / "bl-bad-type.json"
        bl_bad_raw = json.dumps({
            "entries": [{"source": "02-Projects-项目/alpha/CURRENT.md", "target": "x.md", "issue_type": ["BROKEN_LINK"], "approved_by": "D"}]
        }).encode("utf-8")
        bl_bad_t.write_bytes(bl_bad_raw)
        rp_bt, cp_bt = run_lint(str(v), baseline_path=str(bl_bad_t), today_str="2026-12-26")
        self.assertEqual(cp_bt, 2)
        self.assertEqual(_check(rp_bt, "projects.links")["reason"], "INVALID_BASELINE_FILE")
        self.assertEqual(bl_bad_t.read_bytes(), bl_bad_raw)
        (pdir / "CURRENT.md").write_text("# Alpha\n", encoding="utf-8")

        # --- §3.7: Oversized AI-POLICY (>2MB) returns FAIL POLICY_SIZE_EXCEEDED + scan failure UNKNOWN ---
        pol = v / "AI-POLICY.md"
        pol.write_bytes(b"p" * 2_100_000)
        rp_bigp, cp_bigp = run_lint(str(v), today_str="2026-12-26")
        self.assertEqual(cp_bigp, 2)
        self.assertEqual(_check(rp_bigp, "core.entries")["status"], FAIL)
        self.assertEqual(_check(rp_bigp, "core.entries")["reason"], "POLICY_SIZE_EXCEEDED")
        pol.write_text("# AI-POLICY\n", encoding="utf-8")

        # Directory scan PermissionError -> UNKNOWN (not silent PASS)
        orig_scandir = os.scandir

        def _deny_docs(path="."):
            if str(path).replace("\\", "/").endswith("/alpha/docs"):
                raise PermissionError("denied")
            return orig_scandir(path)

        with mock.patch.object(os, "scandir", side_effect=_deny_docs):
            rp_pe, cp_pe = run_lint(str(v), today_str="2026-12-26")
        self.assertEqual(cp_pe, 1)
        self.assertEqual(_check(rp_pe, "projects.registry")["status"], UNKNOWN)
        self.assertEqual(_check(rp_pe, "projects.links")["status"], UNKNOWN)

        # --- §3.8: C04 explicit null status, trailing junk date, future date ---
        cdir = v / "03-Inbox-收件箱/Candidates-候选"
        for cname, payload, exp_reason in (
            ("null-status.json", {"id": "c1", "status": None, "created_at": "2026-12-26T00:00:00Z"}, "INVALID_CANDIDATE_JSON"),
            ("junk-date.json", {"id": "c2", "status": "pending", "created_at": "2026-12-26BAD"}, "INVALID_CANDIDATE_JSON"),
            ("future-date.json", {"id": "c3", "status": "pending", "created_at": "2027-01-01"}, "FUTURE_CANDIDATE_DATE"),
        ):
            fp = cdir / cname
            fp.write_text(json.dumps(payload), encoding="utf-8")
            rp_c, cp_c = run_lint(str(v), today_str="2026-12-26")
            self.assertEqual(cp_c, 1, (cname, rp_c))
            self.assertEqual(_check(rp_c, "inbox.candidates")["reason"], exp_reason, cname)
            fp.unlink()

    def test_p3_review2_items_2_3_4_counterexamples(self) -> None:
        import builtins

        v = self.work / "r3-fix2-v2"
        _build_v2_vault(v)
        pdir = v / "02-Projects-项目/alpha"
        (pdir / "receipts").mkdir(parents=True)
        (pdir / "old-receipt.md").write_text("OLD_RECEIPT_KEYWORD_CARD_SECRET\n", encoding="utf-8")
        (pdir / "new-receipt.md").write_text("NEW_RECEIPT_KEYWORD_CARD_SECRET\n", encoding="utf-8")
        (pdir / "receipts/receipt.md").write_text(
            "- 临时卡接替｜接替日｜2026-12-25｜old-receipt.md｜new-receipt.md\n",
            encoding="utf-8",
        )

        # Item 2: keyword-bearing cards MUST NOT be opened in ANY declaration order
        opened: list[str] = []
        orig_rb = Path.read_bytes
        orig_open = builtins.open

        def _spy_rb(self_p: Path) -> bytes:
            opened.append(str(self_p))
            return orig_rb(self_p)

        def _spy_op(file, *args, **kwargs):
            opened.append(str(file))
            return orig_open(file, *args, **kwargs)

        for decl in (
            "- 临时卡回执｜receipts/receipt.md\n- 临时卡回执｜old-receipt.md\n",
            "- 临时卡回执｜old-receipt.md\n- 临时卡回执｜receipts/receipt.md\n",
            "- 临时卡回执｜receipts/receipt.md\n- 临时卡回执｜new-receipt.md\n",
            "- 临时卡回执｜new-receipt.md\n- 临时卡回执｜receipts/receipt.md\n",
        ):
            (pdir / "README.md").write_text(decl, encoding="utf-8")
            opened.clear()
            with mock.patch.object(Path, "read_bytes", _spy_rb), mock.patch.object(builtins, "open", _spy_op):
                rp, cp = run_lint(str(v), today_str="2026-12-26")
            self.assertEqual(cp, 2, decl)
            self.assertEqual(_check(rp, "temp_cards.due")["status"], FAIL, decl)
            self.assertFalse(
                any("old-receipt.md" in t or "new-receipt.md" in t for t in opened),
                (decl, opened),
            )

        # Reverse direction: card pointing into dedicated receipts/ dir fails RECEIPT_CARD_ROLE_CONFLICT
        (pdir / "receipts/r1.md").write_text(
            "- 临时卡接替｜接替日｜2026-12-25｜receipts/r2.md｜new-receipt.md\n",
            encoding="utf-8",
        )
        (pdir / "receipts/r2.md").write_text("dummy\n", encoding="utf-8")
        (pdir / "README.md").write_text("- 临时卡回执｜receipts/r1.md\n", encoding="utf-8")
        rp_rc, cp_rc = run_lint(str(v), today_str="2026-12-26")
        self.assertEqual(cp_rc, 2)
        tc_rc = _check(rp_rc, "temp_cards.due")
        self.assertTrue(any(it["reason"] == "RECEIPT_CARD_ROLE_CONFLICT" for it in tc_rc["issues"]))  # type: ignore[index]

        # Valid control under dedicated receipts/ dir passes with ZERO card body opens
        (pdir / "README.md").write_text("- 临时卡回执｜receipts/receipt.md\n", encoding="utf-8")
        opened.clear()
        with mock.patch.object(Path, "read_bytes", _spy_rb), mock.patch.object(builtins, "open", _spy_op):
            rp_ok, cp_ok = run_lint(str(v), today_str="2026-12-26")
        self.assertEqual(cp_ok, 0, rp_ok)
        self.assertFalse(any("old-receipt.md" in t or "new-receipt.md" in t for t in opened), opened)
        (pdir / "README.md").write_text("# Alpha\n[CURRENT](CURRENT.md)\n", encoding="utf-8")

        # Item 3a: post-replace receipt readback OSError rolls back BOTH active report and receipt
        p_dir = self.work / "prom-r2"
        p_dir.mkdir()
        s_old = p_dir / "s-old.json"
        s_new = p_dir / "s-new.json"
        act_p = p_dir / "active.json"
        rec_p = p_dir / "receipt.json"
        t0 = datetime.now(timezone.utc) - timedelta(seconds=2)
        r_old, c_old = run_lint(str(v), json_out=str(s_old), run_id="r2-old", today_str="2026-12-26")
        self.assertEqual(c_old, 0)
        t1 = datetime.now(timezone.utc) + timedelta(seconds=2)
        rec_old, pc_old = promote_lint_report(
            s_old, act_p, rec_p, expected_run_id="r2-old", expected_exit_code=0, started_at=t0, completed_at=t1
        )
        self.assertEqual(pc_old, 0)
        old_act_bytes = act_p.read_bytes()
        old_rec_bytes = rec_p.read_bytes()

        r_new, _ = run_lint(str(v), json_out=str(s_new), run_id="r2-new", today_str="2026-12-26")
        orig_replace = os.replace
        armed = {"rec_replaced": False, "failed_once": False}

        def _wrap_replace(src, dst):
            res = orig_replace(src, dst)
            if Path(dst) == rec_p and not armed["failed_once"]:
                armed["rec_replaced"] = True
            return res

        def _fail_rec_rb(self_p: Path) -> bytes:
            if self_p == rec_p and armed["rec_replaced"] and not armed["failed_once"]:
                armed["failed_once"] = True
                raise OSError("post-replace receipt readback failed")
            return orig_rb(self_p)

        with mock.patch.object(os, "replace", side_effect=_wrap_replace), mock.patch.object(Path, "read_bytes", _fail_rec_rb):
            p_pr, c_pr = promote_lint_report(
                s_new, act_p, rec_p,
                expected_run_id="r2-new", expected_exit_code=0,
                started_at=t0, completed_at=datetime.now(timezone.utc) + timedelta(seconds=2),
            )
        self.assertEqual(c_pr, 1)
        self.assertFalse(p_pr["promoted"])
        self.assertTrue(p_pr["previous_preserved"])
        self.assertEqual(act_p.read_bytes(), old_act_bytes)
        self.assertEqual(rec_p.read_bytes(), old_rec_bytes)
        self.assertEqual(list(p_dir.glob(".tmp-*")), [])

        # Item 3b: late third-party modification during rollback fsync MUST NOT be overwritten
        orig_fsync = os.fsync
        tp_bytes = b'{"late_third_party":true}\n'
        tp_state = {"done": False}

        def _inject_late_tp(fd: int) -> None:
            orig_fsync(fd)
            if not tp_state["done"] and list(p_dir.glob(".tmp-rollback-*.part")):
                tp_state["done"] = True
                act_p.write_bytes(tp_bytes)

        with mock.patch.object(
            lint_mod,
            "_atomic_write_json",
            return_value=(False, "INJECTED_PRE_REPLACE_FAIL", False, b"", None),
        ), mock.patch.object(os, "fsync", side_effect=_inject_late_tp):
            p_ltp, c_ltp = promote_lint_report(
                s_new, act_p, rec_p,
                expected_run_id="r2-new", expected_exit_code=0,
                started_at=t0, completed_at=datetime.now(timezone.utc) + timedelta(seconds=2),
            )
        self.assertEqual(c_ltp, 1)
        self.assertFalse(p_ltp["promoted"])
        self.assertFalse(p_ltp["rolled_back"])
        self.assertFalse(p_ltp["previous_preserved"])
        self.assertTrue(p_ltp["third_party_modified"])
        self.assertEqual(act_p.read_bytes(), tp_bytes)
        self.assertEqual(list(p_dir.glob(".tmp-*")), [])
        # Restore active report to r2-old for Item 4 promotion-reject assertions
        act_p.write_bytes(old_act_bytes)

        # Item 4: unhashable list/dict for layout and checks[0].status NEVER raise TypeError
        bad_variants = [
            ("layout-list", lambda o: o.update({"layout": ["v2"]}), "REPORT_LAYOUT_INVALID"),
            ("layout-dict", lambda o: o.update({"layout": {"k": "v"}}), "REPORT_LAYOUT_INVALID"),
            ("status-list", lambda o: o["checks"][0].update({"status": ["PASS"]}), "REPORT_CHECKS_INVALID"),
            ("status-dict", lambda o: o["checks"][0].update({"status": {"s": "PASS"}}), "REPORT_CHECKS_INVALID"),
        ]
        for label, mut, exp_err in bad_variants:
            obj = json.loads(s_old.read_text(encoding="utf-8"))
            mut(obj)
            obj["report_sha256"] = compute_report_sha256(obj)
            bp = p_dir / f"bad-{label}.json"
            bp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
            _vo, verr = verify_lint_report(bp, expected_run_id="r2-old", expected_exit_code=0)
            self.assertEqual(verr, exp_err, label)
            pr_b, pc_b = promote_lint_report(
                bp, act_p, rec_p,
                expected_run_id="r2-item4-" + label, expected_exit_code=0,
                started_at=t0, completed_at=datetime.now(timezone.utc) + timedelta(seconds=2),
            )
            self.assertEqual(pc_b, 1, label)
            self.assertFalse(pr_b["promoted"], label)
            self.assertEqual(act_p.read_bytes(), old_act_bytes, label)
            self.assertEqual(rec_p.read_bytes(), old_rec_bytes, label)

    def test_p3_review3_incomplete_previous_pair_rejected(self) -> None:
        v = self.work / "r3-half-pair"
        _build_v2_vault(v)
        p_dir = self.work / "prom-half"
        p_dir.mkdir()
        s_old = p_dir / "s-old.json"
        s_new = p_dir / "s-new.json"
        t0 = datetime.now(timezone.utc) - timedelta(seconds=2)
        run_lint(str(v), json_out=str(s_old), run_id="hp-old", today_str="2026-12-26")
        run_lint(str(v), json_out=str(s_new), run_id="hp-new", today_str="2026-12-26")
        t1 = datetime.now(timezone.utc) + timedelta(seconds=2)

        # Case 1: active.json exists, receipt.json missing
        d1 = p_dir / "active-only"
        d1.mkdir()
        act1 = d1 / "active.json"
        rec1 = d1 / "receipt.json"
        act1.write_bytes(s_old.read_bytes())
        old_act1 = act1.read_bytes()
        out1, code1 = promote_lint_report(
            s_new, act1, rec1, expected_run_id="hp-new", expected_exit_code=0, started_at=t0, completed_at=t1
        )
        self.assertEqual(code1, 1, out1)
        self.assertEqual(out1["status"], UNKNOWN)
        self.assertEqual(out1["reason"], "INCOMPLETE_PREVIOUS_PAIR")
        self.assertFalse(out1["promoted"])
        self.assertFalse(out1["previous_preserved"])
        self.assertFalse(out1["previous_pair_complete"])
        self.assertTrue(out1["files_unchanged"])
        self.assertFalse(out1["rolled_back"])
        self.assertEqual(act1.read_bytes(), old_act1)
        self.assertFalse(rec1.exists())
        self.assertEqual(list(d1.glob(".tmp-*")), [])

        # Case 2: receipt.json exists, active.json missing
        d2 = p_dir / "receipt-only"
        d2.mkdir()
        act2 = d2 / "active.json"
        rec2 = d2 / "receipt.json"
        # First create a valid receipt via clean full promotion in a separate dir
        d_ok = p_dir / "full-ok"
        d_ok.mkdir()
        ok_rec, ok_c = promote_lint_report(
            s_old, d_ok / "active.json", d_ok / "receipt.json",
            expected_run_id="hp-old", expected_exit_code=0, started_at=t0, completed_at=t1,
        )
        self.assertEqual(ok_c, 0, ok_rec)
        rec2.write_bytes((d_ok / "receipt.json").read_bytes())
        old_rec2 = rec2.read_bytes()
        out2, code2 = promote_lint_report(
            s_new, act2, rec2, expected_run_id="hp-new", expected_exit_code=0, started_at=t0, completed_at=t1
        )
        self.assertEqual(code2, 1, out2)
        self.assertEqual(out2["status"], UNKNOWN)
        self.assertEqual(out2["reason"], "INCOMPLETE_PREVIOUS_PAIR")
        self.assertFalse(out2["promoted"])
        self.assertFalse(out2["previous_preserved"])
        self.assertFalse(out2["previous_pair_complete"])
        self.assertTrue(out2["files_unchanged"])
        self.assertFalse(out2["rolled_back"])
        self.assertEqual(rec2.read_bytes(), old_rec2)
        self.assertFalse(act2.exists())
        self.assertEqual(list(d2.glob(".tmp-*")), [])


if __name__ == "__main__":
    unittest.main()
