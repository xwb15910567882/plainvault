"""CLI entry point for `python -B -m ops`."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime

from .brief import run_brief_compare, run_brief_confirm, run_brief_show, run_brief_sync
from .doctor import run_doctor
from .governance import run_check_skills, run_conflicts, run_init, run_triage_preview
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

    sw = sub.add_parser("safe-write", help="Controlled atomic overwrite of an existing non-restricted vault file")
    sw.add_argument("--root", required=True, help="Explicit vault root directory")
    sw.add_argument("--target", required=True, help="Vault-relative path of the existing target file")
    sw.add_argument("--source", required=True, help="External source file path")
    sw.add_argument("--backup-dir", required=True, help="External directory for exclusive original backup")
    sw.add_argument("--expected-sha256", help="Expected 64-hex SHA-256 of the current target (required with --apply)")
    sw.add_argument("--expected-source-sha256", help="Expected 64-hex SHA-256 of the approved source (required with --apply)")
    sw.add_argument("--apply", action="store_true", help="Apply write after precheck and exclusive backup")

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
        payload, code = run_init(args.target)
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

    return _emit_arg_error("UNKNOWN_COMMAND")


if __name__ == "__main__":
    raise SystemExit(main())
