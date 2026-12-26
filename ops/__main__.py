"""CLI entry point for `python -B -m ops`."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime

from .archive import MAX_BFS_HOPS, run_archive_old, run_archive_plan
from .brief import run_brief_compare, run_brief_confirm, run_brief_show, run_brief_sync
from .doctor import run_doctor
from .governance import run_check_skills, run_conflicts, run_init, run_triage_preview
from .layout import REQUESTED_LAYOUTS
from .lint import run_lint
from .locks import run_check_locks
from .profile import run_read_user
from .reader import MAX_OUTPUT_BYTES, MAX_SEARCH_HITS, MAX_SNIPPET_CHARS, run_outline, run_read_section, run_search
from .refactor import run_refactor_tree
from .restore import run_verify_restore
from .safe_io import run_safe_write

_REV64_RE = re.compile(r"^[0-9A-F]{64}$")


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def _emit_arg_error(reason: str) -> int:
    sys.stderr.write(json.dumps({"schema": 1, "status": "FAIL", "reason": reason}, ensure_ascii=False) + "\n")
    return 2


class _SafeArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that never echoes raw input values, paths, or tracebacks."""

    def error(self, message: str) -> None:  # noqa: ARG002
        _emit_arg_error("INVALID_ARGUMENTS")
        raise SystemExit(2)


def _parse_aware_iso(value: str) -> datetime:
    try:
        dt = datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("invalid ISO timestamp") from exc
    if dt.tzinfo is None:
        raise argparse.ArgumentTypeError("timezone offset required")
    return dt


def build_parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(prog="python -B -m ops", description="Read-only and controlled KB operations")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_SafeArgumentParser)

    doc = sub.add_parser("doctor", help="Run read-only vault health checks")
    doc.add_argument("--root", required=True, help="Explicit vault root directory")
    doc.add_argument("--snapshot-report", help="Optional snapshot JSON report file")
    doc.add_argument("--source", dest="snapshot_source", help="Exact snapshot source label (requires --snapshot-report)")
    doc.add_argument("--snapshot-days", type=int, default=7, help="Freshness window in days (default: 7)")
    doc.add_argument("--now", type=_parse_aware_iso, dest="snapshot_now", help="Optional timezone-aware ISO timestamp for replay")

    res = sub.add_parser("verify-restore", help="Verify byte identity of a restored snapshot directory")
    res.add_argument("--source", required=True, help="Frozen source directory")
    res.add_argument("--restored", required=True, help="Independent restored directory")

    brief = sub.add_parser("brief", help="Manage local current-brief mirrors with relative source_path")
    bsub = brief.add_subparsers(dest="brief_command", required=True, parser_class=_SafeArgumentParser)

    b_show = bsub.add_parser("show", help="Render current-brief mirror to stdout (local view only)")
    b_show.add_argument("--root", required=True, help="Explicit vault root directory")
    b_show.add_argument("--current", required=True, help="Vault-relative path ending with CURRENT.md")

    b_cmp = bsub.add_parser("compare", help="Compare CURRENT.md with mirror in --out-dir")
    b_cmp.add_argument("--root", required=True, help="Explicit vault root directory")
    b_cmp.add_argument("--current", required=True, help="Vault-relative path ending with CURRENT.md")
    b_cmp.add_argument("--out-dir", required=True, help="External mirror directory")

    b_sync = bsub.add_parser("sync", help="Write a new local mirror file without overwriting conflicts")
    b_sync.add_argument("--root", required=True, help="Explicit vault root directory")
    b_sync.add_argument("--current", required=True, help="Vault-relative path ending with CURRENT.md")
    b_sync.add_argument("--out-dir", required=True, help="External mirror directory")

    b_cfm = bsub.add_parser("confirm", help="Write a local manual confirmation declaration")
    b_cfm.add_argument("--root", required=True, help="Explicit vault root directory")
    b_cfm.add_argument("--current", required=True, help="Vault-relative path ending with CURRENT.md")
    b_cfm.add_argument("--out-dir", required=True, help="External mirror directory")
    b_cfm.add_argument("--revision", required=True, help="Full 64-character uppercase SHA-256 revision")
    b_cfm.add_argument("--record", required=True, help="External local confirmation JSON file path")

    tri = sub.add_parser("triage-preview", help="Read-only G2 inbox triage preview")
    tri.add_argument("--root", required=True, help="Explicit vault root directory")
    tri.add_argument("--inbox", default="inbox", help="Vault-relative inbox directory (default: inbox)")
    tri.add_argument("--target-dir", help="Optional vault-relative destination directory for name-conflict check")
    tri.add_argument("--ref-scope", action="append", help="Vault-relative file to scan for references (repeatable)")

    cnf = sub.add_parser("conflicts", help="Scan filenames for sync-conflict markers")
    cnf.add_argument("--root", required=True, help="Explicit vault root directory")
    cnf.add_argument("--ignore-file", help="Optional external file listing known historical conflict relative paths")

    sk = sub.add_parser("check-skills", help="Verify SKILLS-INDEX.md metadata and SHA-256 checksums")
    sk.add_argument("--root", required=True, help="Explicit package root directory containing SKILLS-INDEX.md")

    ini = sub.add_parser("init", help="Initialize an empty target directory with starter allowlist")
    ini.add_argument("--target", required=True, help="Explicit existing empty target directory")
    ini.add_argument("--layout", choices=("legacy", "v2"), default="legacy", help="Starter vault layout (default: legacy)")

    rf = sub.add_parser("refactor-tree", help="Supervised legacy-to-V2 vault migration (default: dry-run)")
    rf.add_argument("--root", required=True, help="Explicit vault root directory")
    rf.add_argument("--work-dir", required=True, help="External work directory for plan and journal")
    rf.add_argument("--target-backup", required=True, help="External backup directory (must not overlap work-dir or vault)")
    rf_mode = rf.add_mutually_exclusive_group()
    rf_mode.add_argument("--dry-run", action="store_true", help="Read-only precheck and plan generation (default)")
    rf_mode.add_argument("--apply", action="store_true", help="Execute approved migration batch")
    rf_mode.add_argument("--verify", action="store_true", help="Verify migration state, hashes, and post-migration lint")
    rf_mode.add_argument("--rollback", action="store_true", help="Reverse verified batch actions without overwriting conflicts")
    rf.add_argument("--plan", help="Explicit plan JSON file inside --work-dir")
    rf.add_argument("--expected-plan-sha256", help="Approved 64-hex SHA-256 of the plan file")
    rf.add_argument("--approve-restricted-move", action="store_true", help="Explicitly authorize verbatim byte-hash move of private/frozen/restricted files")
    rf.add_argument("--confirm-single-writer", action="store_true", help="Manual confirmation of single writer")
    rf.add_argument("--confirm-sync-idle", action="store_true", help="Manual confirmation that external sync is idle")
    rf.add_argument("--confirm-backup-verified", action="store_true", help="Manual confirmation that independent backup is verified")
    rf.add_argument("--retire-empty-legacy-roots", action="store_true", help="Batch-2 only (--apply): retire strictly empty legacy roots")
    rf.add_argument("--today", help="Optional explicit YYYY-MM-DD date for verify lint")

    sw = sub.add_parser("safe-write", help="Controlled atomic overwrite of an existing non-restricted vault file")
    sw.add_argument("--root", required=True, help="Explicit vault root directory")
    sw.add_argument("--target", required=True, help="Vault-relative path of the existing target file")
    sw.add_argument("--source", required=True, help="External source file path")
    sw.add_argument("--backup-dir", required=True, help="External directory for exclusive original backup")
    sw.add_argument("--expected-sha256", help="Expected 64-hex SHA-256 of the current target (required with --apply)")
    sw.add_argument("--expected-source-sha256", help="Expected 64-hex SHA-256 of the approved source (required with --apply)")
    sw.add_argument("--apply", action="store_true", help="Apply write after precheck and exclusive backup")

    ru = sub.add_parser("read-user", help="Read approved L1 heading map or exact L1 section from USER.md")
    ru.add_argument("--root", required=True, help="Explicit vault root directory")
    ru.add_argument("--section", help="Exact approved L1 heading title")
    ru.add_argument("--layout", choices=REQUESTED_LAYOUTS, default="auto")
    ru.add_argument("--legacy-only", action="store_true")

    ol = sub.add_parser("outline", help="Show Markdown heading outline for an active project file")
    ol.add_argument("--root", required=True, help="Explicit vault root directory")
    ol.add_argument("--project", required=True, help="Single-segment registered active project id")
    ol.add_argument("--file", dest="file_rel", required=True, help="Vault-relative file path within the project")
    ol.add_argument("--layout", choices=REQUESTED_LAYOUTS, default="auto")
    ol.add_argument("--legacy-only", action="store_true")

    rs = sub.add_parser("read-section", help="Read one Markdown section by exact heading match")
    rs.add_argument("--root", required=True, help="Explicit vault root directory")
    rs.add_argument("--project", required=True, help="Single-segment registered active project id")
    rs.add_argument("--file", dest="file_rel", required=True, help="Vault-relative file path within the project")
    rs.add_argument("--heading", required=True, help="Exact heading title (no prefix fallback)")
    rs.add_argument("--max-output-bytes", type=int, default=MAX_OUTPUT_BYTES)
    rs.add_argument("--layout", choices=REQUESTED_LAYOUTS, default="auto")
    rs.add_argument("--legacy-only", action="store_true")

    sr = sub.add_parser("search", help="Bounded literal search inside one active registered project")
    sr.add_argument("--root", required=True, help="Explicit vault root directory")
    sr.add_argument("--project", required=True, help="Single-segment registered active project id")
    sr.add_argument("--query", required=True, help="Literal search query")
    sr.add_argument("--max-hits", type=int, default=MAX_SEARCH_HITS)
    sr.add_argument("--max-snippet-chars", type=int, default=MAX_SNIPPET_CHARS)
    sr.add_argument("--layout", choices=REQUESTED_LAYOUTS, default="auto")
    sr.add_argument("--legacy-only", action="store_true")

    ao = sub.add_parser("archive-old", help="Preview or move one approved non-final, unreferenced file")
    ao.add_argument("--root", required=True, help="Explicit vault root directory")
    ao.add_argument("--target", required=True, help="Vault-relative target file path")
    ao.add_argument("--dest-dir", help="Optional vault-relative destination directory")
    ao.add_argument("--backup-dir", help="External backup directory (required with --apply)")
    ao.add_argument("--expected-sha256", help="Expected 64-hex SHA-256 of the target (required with --apply)")
    ao.add_argument("--apply", action="store_true", help="Move the single approved file with receipt")
    ao.add_argument("--layout", choices=REQUESTED_LAYOUTS, default="auto")
    ao.add_argument("--legacy-only", action="store_true")

    ap = sub.add_parser("archive-plan", help="Read-only cold archive inventory written outside the vault")
    ap.add_argument("--root", required=True, help="Explicit vault root directory")
    ap.add_argument("--archive-root", required=True, help="Vault-relative directory to inventory")
    ap.add_argument("--out", required=True, help="External JSON plan output path (never overwrites)")
    ap.add_argument("--today", help="Explicit YYYY-MM-DD date for age calculation")
    ap.add_argument("--media-id", help="Independent physical media identifier")
    ap.add_argument("--copy-verified", action="store_true", help="Confirm independent copy verification")
    ap.add_argument("--layout", choices=REQUESTED_LAYOUTS, default="auto")
    ap.add_argument("--legacy-only", action="store_true")

    cl = sub.add_parser("check-locks", help="Read-only Windows process presence precheck")
    cl.add_argument("--json", action="store_true", help="Emit JSON summary (default output is JSON)")

    lt = sub.add_parser("lint", help="Unified read-only daily vault lint with atomic JSON report")
    lt.add_argument("--root", required=True, help="Explicit vault root directory")
    lt.add_argument("--layout", choices=REQUESTED_LAYOUTS, default="auto")
    lt.add_argument("--legacy-only", action="store_true")
    lt.add_argument("--gate", action="store_true", help="Emit machine-readable gate summary (only PASS exits 0)")
    lt.add_argument("--quiet", action="store_true", help="Reduce human-readable passing check details")
    lt.add_argument("--baseline", help="Optional external historical link baseline JSON")
    lt.add_argument("--json-out", help="Optional external report JSON output path (atomic verified)")
    lt.add_argument("--run-id", help="Optional explicit run identifier")
    lt.add_argument("--today", help="Optional explicit YYYY-MM-DD natural date")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return code

    if args.command == "doctor":
        if (args.snapshot_report is None) != (args.snapshot_source is None):
            return _emit_arg_error("SNAPSHOT_ARGS_INCOMPLETE")
        if args.snapshot_days < 0:
            return _emit_arg_error("INVALID_SNAPSHOT_DAYS")
        payload, code = run_doctor(
            args.root,
            snapshot_report=args.snapshot_report,
            snapshot_source=args.snapshot_source,
            snapshot_days=args.snapshot_days,
            snapshot_now=args.snapshot_now,
        )
        _emit(payload)
        return code

    if args.command == "verify-restore":
        payload, code = run_verify_restore(args.source, args.restored)
        _emit(payload)
        return code

    if args.command == "brief":
        if args.brief_command == "show":
            document, warn, code = run_brief_show(args.root, args.current)
            if code != 0 or document is None:
                sys.stderr.write(json.dumps(warn or {"schema": 1, "status": "FAIL", "reason": "UNKNOWN"}, ensure_ascii=False, sort_keys=True) + "\n")
                return code
            if warn is not None:
                sys.stderr.write(json.dumps(warn, ensure_ascii=False, sort_keys=True) + "\n")
            sys.stdout.buffer.write(document.encode("utf-8"))
            return 0
        if args.brief_command == "compare":
            payload, code = run_brief_compare(args.root, args.current, args.out_dir)
            _emit(payload)
            return code
        if args.brief_command == "sync":
            payload, code = run_brief_sync(args.root, args.current, args.out_dir)
            _emit(payload)
            return code
        if args.brief_command == "confirm":
            if not _REV64_RE.fullmatch(args.revision):
                return _emit_arg_error("INVALID_REVISION")
            payload, code = run_brief_confirm(args.root, args.current, args.out_dir, args.revision, args.record)
            _emit(payload)
            return code

    if args.command == "triage-preview":
        payload, code = run_triage_preview(
            args.root,
            inbox_rel=args.inbox,
            target_dir_rel=args.target_dir,
            ref_scope_rels=args.ref_scope,
        )
        _emit(payload)
        return code

    if args.command == "conflicts":
        payload, code = run_conflicts(args.root, ignore_file=args.ignore_file)
        _emit(payload)
        return code

    if args.command == "check-skills":
        payload, code = run_check_skills(args.root)
        _emit(payload)
        return code

    if args.command == "init":
        payload, code = run_init(args.target, layout=args.layout)
        _emit(payload)
        return code

    if args.command == "refactor-tree":
        if args.apply:
            mode = "apply"
        elif args.verify:
            mode = "verify"
        elif args.rollback:
            mode = "rollback"
        else:
            mode = "dry-run"
        if args.retire_empty_legacy_roots and mode != "apply":
            return _emit_arg_error("RETIRE_REQUIRES_APPLY")
        if args.expected_plan_sha256 is not None and not _REV64_RE.fullmatch(args.expected_plan_sha256.strip().upper()):
            return _emit_arg_error("INVALID_EXPECTED_PLAN_SHA256")
        if mode != "dry-run" and (not args.plan or args.expected_plan_sha256 is None):
            return _emit_arg_error("PLAN_AND_SHA256_REQUIRED")
        payload, code = run_refactor_tree(
            args.root,
            args.work_dir,
            args.target_backup,
            mode=mode,
            plan_path_str=args.plan,
            expected_plan_sha256=args.expected_plan_sha256,
            approve_restricted_move=args.approve_restricted_move,
            confirm_single_writer=args.confirm_single_writer,
            confirm_sync_idle=args.confirm_sync_idle,
            confirm_backup_verified=args.confirm_backup_verified,
            retire_empty_legacy_roots=args.retire_empty_legacy_roots,
            today_str=args.today,
        )
        _emit(payload)
        return code

    if args.command == "safe-write":
        if args.expected_sha256 is not None and not _REV64_RE.fullmatch(args.expected_sha256.strip().upper()):
            return _emit_arg_error("INVALID_EXPECTED_SHA256")
        if args.expected_source_sha256 is not None and not _REV64_RE.fullmatch(args.expected_source_sha256.strip().upper()):
            return _emit_arg_error("INVALID_EXPECTED_SOURCE_SHA256")
        if args.apply and args.expected_sha256 is None:
            return _emit_arg_error("EXPECTED_SHA256_REQUIRED")
        if args.apply and args.expected_source_sha256 is None:
            return _emit_arg_error("EXPECTED_SOURCE_SHA256_REQUIRED")
        payload, code = run_safe_write(
            args.root,
            args.target,
            args.source,
            args.backup_dir,
            expected_sha256=args.expected_sha256,
            expected_source_sha256=args.expected_source_sha256,
            apply=args.apply,
        )
        _emit(payload)
        return code

    if args.command == "read-user":
        payload, code = run_read_user(
            args.root,
            section=args.section,
            requested_layout=args.layout,
            legacy_only=args.legacy_only,
        )
        _emit(payload)
        return code

    if args.command == "outline":
        payload, code = run_outline(
            args.root,
            args.project,
            args.file_rel,
            requested_layout=args.layout,
            legacy_only=args.legacy_only,
        )
        _emit(payload)
        return code

    if args.command == "read-section":
        if args.max_output_bytes < 1:
            return _emit_arg_error("INVALID_MAX_OUTPUT_BYTES")
        payload, code = run_read_section(
            args.root,
            args.project,
            args.file_rel,
            args.heading,
            max_output_bytes=args.max_output_bytes,
            requested_layout=args.layout,
            legacy_only=args.legacy_only,
        )
        _emit(payload)
        return code

    if args.command == "search":
        if args.max_hits < 1 or args.max_snippet_chars < 20:
            return _emit_arg_error("INVALID_SEARCH_LIMITS")
        payload, code = run_search(
            args.root,
            args.project,
            args.query,
            max_hits=args.max_hits,
            max_snippet_chars=args.max_snippet_chars,
            requested_layout=args.layout,
            legacy_only=args.legacy_only,
        )
        _emit(payload)
        return code

    if args.command == "archive-old":
        if args.expected_sha256 is not None and not _REV64_RE.fullmatch(args.expected_sha256.strip().upper()):
            return _emit_arg_error("INVALID_EXPECTED_SHA256")
        if args.apply and args.expected_sha256 is None:
            return _emit_arg_error("EXPECTED_SHA256_REQUIRED")
        if args.apply and not args.backup_dir:
            return _emit_arg_error("BACKUP_DIR_REQUIRED")
        payload, code = run_archive_old(
            args.root,
            args.target,
            dest_dir_rel=args.dest_dir,
            backup_dir_str=args.backup_dir,
            expected_sha256=args.expected_sha256,
            apply=args.apply,
            requested_layout=args.layout,
            legacy_only=args.legacy_only,
        )
        _emit(payload)
        return code

    if args.command == "archive-plan":
        payload, code = run_archive_plan(
            args.root,
            args.archive_root,
            args.out,
            today_str=args.today,
            media_id=args.media_id,
            copy_verified=args.copy_verified,
            requested_layout=args.layout,
            legacy_only=args.legacy_only,
        )
        _emit(payload)
        return code

    if args.command == "check-locks":
        _ = MAX_BFS_HOPS  # keep module reference explicit
        payload, code = run_check_locks()
        _emit(payload)
        return code

    if args.command == "lint":
        payload, code = run_lint(
            args.root,
            requested_layout=args.layout,
            legacy_only=args.legacy_only,
            baseline_path=args.baseline,
            json_out=args.json_out,
            run_id=args.run_id,
            today_str=args.today,
            gate=args.gate,
            quiet=args.quiet,
        )
        _emit(payload)
        return code

    return _emit_arg_error("UNKNOWN_COMMAND")


if __name__ == "__main__":
    raise SystemExit(main())
