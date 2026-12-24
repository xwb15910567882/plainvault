"""CLI entry point for `python -B -m ops`."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime

from .doctor import run_doctor
from .restore import run_verify_restore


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
    parser = _SafeArgumentParser(prog="python -B -m ops", description="Read-only KB operations checks")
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

    return _emit_arg_error("UNKNOWN_COMMAND")


if __name__ == "__main__":
    raise SystemExit(main())
