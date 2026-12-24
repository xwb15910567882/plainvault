"""Offline Python 3.12 stdlib CLI for explicit local candidate closeout.

Usage (from repository root):
  python -m closeout.cli inspect-export --root <dir> --file <path>
  python -m closeout.cli screen --root <dir> --db <path> --provider <codex|agy|dsh|export> --thread <id> --input <path> [--conversation <cid>] [--keyword <kw> ...] [--review-keyword <kw> ...]
  python -m closeout.cli review-list --root <dir> --db <path>
  python -m closeout.cli review-decide --root <dir> --db <path> --fingerprint <fp> --decision <approved|rejected|needs_source> --inspect-confirmed
  python -m closeout.cli export-approved --root <dir> --db <path> --export-dir <dir> --source-sha256 <sha256>
  python -m closeout.cli verify-integrity

Strictly offline: no default path discovery, no hooks, no model HTTP services, no Vault writes.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from . import compute_package_hashes
from .boundaries import BoundaryError
from .privacy import p3_safe
from .readers import (
    ExportImportError,
    export_user_rows,
    inspect_export,
    list_export_conversations,
    read_client_export_file,
)
from .review import HumanReviewSession, ReviewError, SchemaValidationError
from .routing import FullscopeSelector, ReplyError
from .store import CloseoutError, process_incremental


class OfflineKeywordSender:
    """Deterministic offline rule sender for dry-run and testing (no model calls)."""

    def __init__(self, candidate_keywords: Sequence[str], review_keywords: Sequence[str]) -> None:
        self.candidate_keywords = tuple(k for k in candidate_keywords if k)
        self.review_keywords = tuple(k for k in review_keywords if k)

    def ready(self) -> None:
        return None

    def send(self, body: list[dict[str, object]]) -> str:
        candidate_ids: list[int] = []
        review_ids: list[int] = []
        for row in body:
            idx = int(row["id"])
            text = str(row["text"])
            if any(kw in text for kw in self.review_keywords):
                review_ids.append(idx)
            if any(kw in text for kw in self.candidate_keywords):
                candidate_ids.append(idx)
        return json.dumps({"candidate_ids": candidate_ids, "review_ids": review_ids}, ensure_ascii=False)


def _cmd_inspect_export(args: argparse.Namespace) -> dict[str, object]:
    src = inspect_export(args.root, args.file)
    rows = list_export_conversations(args.root, src)
    return {
        "digest": src.digest,
        "member": src.member,
        "conversations": [
            {"id": cid, "node_count": count, "title": title}
            for cid, count, title in rows
        ],
    }


def _cmd_screen(args: argparse.Namespace) -> dict[str, object]:
    if args.provider == "export":
        if not args.conversation:
            raise ExportImportError("CONVERSATION_REQUIRED_FOR_EXPORT")
        src = inspect_export(args.root, args.input)
        rows = export_user_rows(args.root, src, args.conversation)
        source_sha256 = src.digest
    else:
        rows, upper_digest = read_client_export_file(
            args.root,
            args.input,
            args.provider,
            args.thread,
            fmt=args.format,
        )
        source_sha256 = upper_digest.lower()

    selector = FullscopeSelector(
        OfflineKeywordSender(args.keyword or (), args.review_keyword or ())
    )
    summary = process_incremental(
        args.db,
        args.provider,
        args.thread,
        rows,
        selector,
        smart_resume=not args.from_start,
        precheck=p3_safe,
        batch=True,
        allowed_root=args.root,
    )
    return {
        "provider": args.provider,
        "thread": args.thread,
        "source_sha256": source_sha256,
        "processed": summary.processed,
        "blocked": summary.blocked,
        "added": summary.added,
        "skipped_empty": summary.skipped_empty,
        "resumed_from": summary.resumed_from,
        "vault_written": False,
    }


def _cmd_review_list(args: argparse.Namespace) -> dict[str, object]:
    session = HumanReviewSession(args.root, args.db)
    view = session.grouped_view()
    return {
        "candidate_count": len(view["candidate"]),
        "review_count": len(view["review"]),
        "view": view,
    }


def _cmd_review_decide(args: argparse.Namespace) -> dict[str, object]:
    session = HumanReviewSession(args.root, args.db)
    if args.inspect_confirmed:
        inspected = session.inspect(args.fingerprint)
    else:
        inspected = None
    record = session.decide(
        args.fingerprint,
        args.decision,
        note=args.note or "",
    )
    return {
        "inspected_quote_length": len(str(inspected["text"])) if inspected else 0,
        "decision_record": record,
        "vault_written": False,
    }


def _cmd_export_approved(args: argparse.Namespace) -> dict[str, object]:
    session = HumanReviewSession(args.root, args.db)
    return session.export_approved_batch(
        args.export_dir,
        source_fingerprint=args.source_sha256,
        candidate_type=args.candidate_type,
        sensitivity=args.sensitivity,
        max_items=args.max_items,
    )


def _cmd_verify_integrity(_: argparse.Namespace) -> dict[str, object]:
    hashes = compute_package_hashes()
    return {"file_count": len(hashes), "sha256": hashes}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="closeout.cli",
        description="Offline Python 3.12 stdlib-only local candidate closeout tool.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ins = sub.add_parser("inspect-export", help="List conversations in an explicit JSON/ZIP export.")
    p_ins.add_argument("--root", required=True, help="Explicitly authorized sandbox root directory.")
    p_ins.add_argument("--file", required=True, help="Explicit JSON or ZIP export path inside --root.")
    p_ins.set_defaults(func=_cmd_inspect_export)

    p_scr = sub.add_parser("screen", help="Incrementally screen an explicitly selected export file offline.")
    p_scr.add_argument("--root", required=True, help="Explicitly authorized sandbox root directory.")
    p_scr.add_argument("--db", required=True, help="SQLite review database path inside --root.")
    p_scr.add_argument("--provider", required=True, choices=("codex", "agy", "dsh", "export"))
    p_scr.add_argument("--thread", required=True, help="Explicit thread/session identifier.")
    p_scr.add_argument("--input", required=True, help="Explicit export file path inside --root.")
    p_scr.add_argument("--conversation", help="Conversation ID (required when --provider=export).")
    p_scr.add_argument("--format", default="auto", choices=("auto", "native", "rollout"))
    p_scr.add_argument("--from-start", action="store_true", help="Disable smart-resume from last closeout trigger.")
    p_scr.add_argument("--keyword", action="append", default=[], help="Offline rule keyword for 待确认.")
    p_scr.add_argument("--review-keyword", action="append", default=[], help="Offline rule keyword for 待核.")
    p_scr.set_defaults(func=_cmd_screen)

    p_rl = sub.add_parser("review-list", help="List pending candidates grouped for human review.")
    p_rl.add_argument("--root", required=True)
    p_rl.add_argument("--db", required=True)
    p_rl.set_defaults(func=_cmd_review_list)

    p_rd = sub.add_parser("review-decide", help="Record an explicit human review decision.")
    p_rd.add_argument("--root", required=True)
    p_rd.add_argument("--db", required=True)
    p_rd.add_argument("--fingerprint", required=True)
    p_rd.add_argument("--decision", required=True, choices=("approved", "rejected", "needs_source"))
    p_rd.add_argument("--note", default="")
    p_rd.add_argument("--inspect-confirmed", action="store_true", help="Caller attests to inspection. No interactive check.")
    p_rd.set_defaults(func=_cmd_review_decide)

    p_ex = sub.add_parser("export-approved", help="Export human-approved candidates without overwriting.")
    p_ex.add_argument("--root", required=True)
    p_ex.add_argument("--db", required=True)
    p_ex.add_argument("--export-dir", required=True)
    p_ex.add_argument("--source-sha256", required=True)
    p_ex.add_argument("--candidate-type", default="preference")
    p_ex.add_argument("--sensitivity", default="internal")
    p_ex.add_argument("--max-items", type=int, default=5)
    p_ex.set_defaults(func=_cmd_export_approved)

    p_vi = sub.add_parser("verify-integrity", help="Print SHA-256 hashes of adapted closeout package files.")
    p_vi.set_defaults(func=_cmd_verify_integrity)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        payload = args.func(args)
    except (
        BoundaryError,
        CloseoutError,
        ExportImportError,
        ReplyError,
        ReviewError,
        SchemaValidationError,
        ValueError,
    ) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, "result": payload}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
