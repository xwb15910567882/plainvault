"""Offline Python 3.12 stdlib-only local candidate closeout package.

Strictly offline:
- No default session/history discovery or user-profile scanning.
- No client hooks, background daemons, local model HTTP services, or Vault/USER.md auto-writes.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from .boundaries import BoundaryError, ensure_safe_db_path, ensure_within_root, validate_allowed_root
from .privacy import (
    MAX_SAFE_TEXT_LEN,
    SENSITIVE,
    exclude_one_batch_option,
    is_safe_for_screening,
    p3_safe,
    preview_snippet,
)
from .readers import (
    ExportImportError,
    ExportSource,
    MAX_BYTES,
    codex_native_page,
    export_user_rows,
    inspect_export,
    list_export_conversations,
    parse,
    parse_codex_rollout,
    read_client_export_file,
    read_selected_export,
    reopen_export_span,
)
from .review import (
    HumanReviewSession,
    ReviewError,
    SchemaValidationError,
    build_event_records,
    render_reviewed_markdown,
    validate_candidate_record,
    validate_event_record,
)
from .routing import (
    DIRECT_LIMIT_CHARS,
    DIRECT_LIMIT_MESSAGES,
    FullscopeSelector,
    PROVIDER_NAMES,
    ReplyError,
    Routed,
    Window,
    closeout_once,
    enc,
    make_view,
    validate_reply,
)
from .store import (
    CloseoutError,
    Outcome,
    PROVIDERS,
    ScreenSummary,
    TRIGGERS,
    enroll,
    get_bookmark,
    pending,
    process_incremental,
    run,
)

PACKAGE_FILES = (
    "__init__.py",
    "boundaries.py",
    "cli.py",
    "privacy.py",
    "readers.py",
    "review.py",
    "routing.py",
    "store.py",
    "schemas/candidate.schema.json",
    "schemas/event.schema.json",
)


def compute_package_hashes(package_dir: Path | None = None) -> dict[str, str]:
    """Compute auditable SHA-256 hashes for core modules and schema files."""
    base = (package_dir or Path(__file__).resolve().parent).resolve(strict=True)
    hashes: dict[str, str] = {}
    for rel in PACKAGE_FILES:
        target = (base / rel).resolve(strict=True)
        if not target.is_relative_to(base) or not target.is_file():
            raise BoundaryError("PACKAGE_INTEGRITY_PATH_ERROR")
        hashes[rel] = hashlib.sha256(target.read_bytes()).hexdigest()
    return hashes


__all__ = [
    "BoundaryError",
    "CloseoutError",
    "DIRECT_LIMIT_CHARS",
    "DIRECT_LIMIT_MESSAGES",
    "ExportImportError",
    "ExportSource",
    "FullscopeSelector",
    "HumanReviewSession",
    "MAX_BYTES",
    "MAX_SAFE_TEXT_LEN",
    "Outcome",
    "PACKAGE_FILES",
    "PROVIDERS",
    "PROVIDER_NAMES",
    "ReplyError",
    "ReviewError",
    "Routed",
    "SENSITIVE",
    "SchemaValidationError",
    "ScreenSummary",
    "TRIGGERS",
    "Window",
    "build_event_records",
    "closeout_once",
    "codex_native_page",
    "compute_package_hashes",
    "enc",
    "enroll",
    "ensure_safe_db_path",
    "ensure_within_root",
    "exclude_one_batch_option",
    "export_user_rows",
    "get_bookmark",
    "inspect_export",
    "is_safe_for_screening",
    "list_export_conversations",
    "make_view",
    "p3_safe",
    "parse",
    "parse_codex_rollout",
    "pending",
    "preview_snippet",
    "process_incremental",
    "read_client_export_file",
    "read_selected_export",
    "render_reviewed_markdown",
    "reopen_export_span",
    "run",
    "validate_allowed_root",
    "validate_candidate_record",
    "validate_event_record",
    "validate_reply",
]
