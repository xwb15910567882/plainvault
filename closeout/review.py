"""Offline human review workflow, JSON schema validators, and non-overwriting local export.

"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
from typing import Sequence

from .boundaries import ensure_safe_db_path, ensure_within_root
from .routing import PROVIDER_NAMES, make_view
from .store import _open, pending

CANDIDATE_ID_RE = re.compile(r"^cand-[A-Za-z0-9-]+$")
ISO_DATETIME_RE = re.compile(
    r"^(?!0000)(?:(?:[0-9]{4}-(?:(?:0[13578]|1[02])-(?:0[1-9]|[12][0-9]|3[01])|"
    r"(?:0[469]|11)-(?:0[1-9]|[12][0-9]|30)|02-(?:0[1-9]|1[0-9]|2[0-8])))|"
    r"(?:(?:[0-9]{2}(?:0[48]|[2468][048]|[13579][26])|(?:[02468][048]|[13579][26])00)-02-29))"
    r"T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$"
)
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
UPPER_SHA256_RE = re.compile(r"^[A-F0-9]{64}$")
LOWER_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

CANDIDATE_TYPES = frozenset({"profile", "preference", "goal", "project", "decision", "knowledge", "event"})
CANDIDATE_ASSERTIONS = frozenset({"user_explicit", "source_verified", "agent_inference"})
CANDIDATE_VERIFICATIONS = frozenset({"confirmed", "source_checked", "pending", "conflict"})
CANDIDATE_SENSITIVITIES = frozenset({"public", "internal", "sensitive"})
CANDIDATE_STATUSES = frozenset({"pending", "approved", "rejected", "merged", "needs_source", "duplicate", "archived"})
EVENT_STATUSES = frozenset({"new", "parsed", "processed", "parse_failed", "duplicate"})
HUMAN_DECISIONS = frozenset({"approved", "rejected", "needs_source"})


class SchemaValidationError(ValueError):
    """Raised when an event or candidate record violates its JSON schema contract."""


class ReviewError(ValueError):
    """Raised when human review ordering, scope, or non-overwrite export rules are violated."""


def _is_nonempty_str(val: object) -> bool:
    return isinstance(val, str) and len(val) >= 1


def _is_str_or_null(val: object) -> bool:
    return val is None or isinstance(val, str)


def validate_candidate_record(obj: dict[str, object]) -> None:
    """Validate an object strictly against schemas/candidate.schema.json."""
    if not isinstance(obj, dict):
        raise SchemaValidationError("CANDIDATE_NOT_OBJECT")
    required = {
        "id",
        "created_at",
        "type",
        "content",
        "source",
        "assertion",
        "verification",
        "sensitivity",
        "status",
    }
    allowed = required | {"proposed_target", "review_due", "decision"}
    keys = set(obj.keys())
    if not required.issubset(keys):
        raise SchemaValidationError("CANDIDATE_MISSING_REQUIRED")
    if not keys.issubset(allowed):
        raise SchemaValidationError("CANDIDATE_ADDITIONAL_PROPERTY")

    if not isinstance(obj["id"], str) or not CANDIDATE_ID_RE.fullmatch(obj["id"]):
        raise SchemaValidationError("CANDIDATE_INVALID_ID")
    if not isinstance(obj["created_at"], str) or not ISO_DATETIME_RE.fullmatch(obj["created_at"]):
        raise SchemaValidationError("CANDIDATE_INVALID_CREATED_AT")
    if obj["type"] not in CANDIDATE_TYPES:
        raise SchemaValidationError("CANDIDATE_INVALID_TYPE")
    if not _is_nonempty_str(obj["content"]):
        raise SchemaValidationError("CANDIDATE_INVALID_CONTENT")

    src = obj["source"]
    if not isinstance(src, dict):
        raise SchemaValidationError("CANDIDATE_INVALID_SOURCE")
    src_required = {"path", "quote"}
    src_allowed = src_required | {"sha256", "capture_id"}
    src_keys = set(src.keys())
    if not src_required.issubset(src_keys) or not src_keys.issubset(src_allowed):
        raise SchemaValidationError("CANDIDATE_INVALID_SOURCE_FIELDS")
    if not _is_nonempty_str(src["path"]) or not _is_nonempty_str(src["quote"]):
        raise SchemaValidationError("CANDIDATE_INVALID_SOURCE_VALUES")
    if "sha256" in src and not _is_str_or_null(src["sha256"]):
        raise SchemaValidationError("CANDIDATE_INVALID_SOURCE_SHA256")
    if "capture_id" in src and not _is_str_or_null(src["capture_id"]):
        raise SchemaValidationError("CANDIDATE_INVALID_CAPTURE_ID")

    if obj["assertion"] not in CANDIDATE_ASSERTIONS:
        raise SchemaValidationError("CANDIDATE_INVALID_ASSERTION")
    if obj["verification"] not in CANDIDATE_VERIFICATIONS:
        raise SchemaValidationError("CANDIDATE_INVALID_VERIFICATION")
    if obj["sensitivity"] not in CANDIDATE_SENSITIVITIES:
        raise SchemaValidationError("CANDIDATE_INVALID_SENSITIVITY")
    if obj["status"] not in CANDIDATE_STATUSES:
        raise SchemaValidationError("CANDIDATE_INVALID_STATUS")

    if "proposed_target" in obj and not _is_str_or_null(obj["proposed_target"]):
        raise SchemaValidationError("CANDIDATE_INVALID_PROPOSED_TARGET")
    if "decision" in obj and not _is_str_or_null(obj["decision"]):
        raise SchemaValidationError("CANDIDATE_INVALID_DECISION")
    if "review_due" in obj and obj["review_due"] is not None:
        if not isinstance(obj["review_due"], str) or not ISO_DATE_RE.fullmatch(obj["review_due"]):
            raise SchemaValidationError("CANDIDATE_INVALID_REVIEW_DUE")
        try:
            datetime.strptime(obj["review_due"], "%Y-%m-%d")
        except ValueError as exc:
            raise SchemaValidationError("CANDIDATE_INVALID_REVIEW_DUE") from exc


def validate_event_record(obj: dict[str, object]) -> None:
    """Validate an object strictly against schemas/event.schema.json (including allOf rules)."""
    if not isinstance(obj, dict):
        raise SchemaValidationError("EVENT_NOT_OBJECT")
    required = {
        "schema_version",
        "capture_id",
        "parent_capture_id",
        "import_batch_id",
        "source",
        "event",
        "provenance",
        "processing",
    }
    if set(obj.keys()) != required:
        raise SchemaValidationError("EVENT_INVALID_KEYS")
    if obj["schema_version"] != "1.0":
        raise SchemaValidationError("EVENT_INVALID_SCHEMA_VERSION")
    if not _is_nonempty_str(obj["capture_id"]) or not _is_nonempty_str(obj["import_batch_id"]):
        raise SchemaValidationError("EVENT_INVALID_IDS")
    if not _is_str_or_null(obj["parent_capture_id"]):
        raise SchemaValidationError("EVENT_INVALID_PARENT_CAPTURE_ID")

    src = obj["source"]
    src_keys = {"provider", "product", "account_scope", "session_id", "event_id", "model", "capture_method"}
    if not isinstance(src, dict) or set(src.keys()) != src_keys:
        raise SchemaValidationError("EVENT_INVALID_SOURCE")
    if not all(_is_nonempty_str(src[k]) for k in ("provider", "product", "capture_method")):
        raise SchemaValidationError("EVENT_INVALID_SOURCE_VALUES")
    if not all(_is_str_or_null(src[k]) for k in ("account_scope", "session_id", "event_id", "model")):
        raise SchemaValidationError("EVENT_INVALID_SOURCE_NULLABLES")

    ev = obj["event"]
    if not isinstance(ev, dict) or set(ev.keys()) != {"timestamp", "role", "type", "content"}:
        raise SchemaValidationError("EVENT_INVALID_BODY")
    ts = ev["timestamp"]
    if ts is not None and (not isinstance(ts, str) or not ISO_DATETIME_RE.fullmatch(ts)):
        raise SchemaValidationError("EVENT_INVALID_TIMESTAMP")
    if not _is_str_or_null(ev["role"]) or not _is_nonempty_str(ev["type"]) or not _is_nonempty_str(ev["content"]):
        raise SchemaValidationError("EVENT_INVALID_BODY_VALUES")

    prov = obj["provenance"]
    prov_keys = {"source_file", "source_locator", "source_hash", "content_hash", "parser_version"}
    if not isinstance(prov, dict) or set(prov.keys()) != prov_keys:
        raise SchemaValidationError("EVENT_INVALID_PROVENANCE")
    if not _is_nonempty_str(prov["source_file"]) or not _is_nonempty_str(prov["parser_version"]):
        raise SchemaValidationError("EVENT_INVALID_PROVENANCE_VALUES")
    if not _is_str_or_null(prov["source_locator"]):
        raise SchemaValidationError("EVENT_INVALID_SOURCE_LOCATOR")
    if not isinstance(prov["source_hash"], str) or not UPPER_SHA256_RE.fullmatch(prov["source_hash"]):
        raise SchemaValidationError("EVENT_INVALID_SOURCE_HASH")
    if not isinstance(prov["content_hash"], str) or not UPPER_SHA256_RE.fullmatch(prov["content_hash"]):
        raise SchemaValidationError("EVENT_INVALID_CONTENT_HASH")

    proc = obj["processing"]
    if not isinstance(proc, dict) or set(proc.keys()) != {"status", "duplicate_of", "curator_batch", "error"}:
        raise SchemaValidationError("EVENT_INVALID_PROCESSING")
    status = proc["status"]
    if status not in EVENT_STATUSES:
        raise SchemaValidationError("EVENT_INVALID_PROCESSING_STATUS")
    if not _is_str_or_null(proc["curator_batch"]):
        raise SchemaValidationError("EVENT_INVALID_CURATOR_BATCH")

    # Conditional allOf rules from event.schema.json
    if status == "parse_failed":
        err = proc["error"]
        if not isinstance(err, dict) or set(err.keys()) != {"code", "message", "retryable"}:
            raise SchemaValidationError("EVENT_PARSE_FAILED_REQUIRES_ERROR")
        if not _is_nonempty_str(err["code"]) or not _is_nonempty_str(err["message"]) or type(err["retryable"]) is not bool:
            raise SchemaValidationError("EVENT_INVALID_ERROR_OBJECT")
    else:
        if proc["error"] is not None:
            raise SchemaValidationError("EVENT_NON_FAILED_MUST_HAVE_NULL_ERROR")

    if status == "duplicate":
        if not _is_nonempty_str(proc["duplicate_of"]):
            raise SchemaValidationError("EVENT_DUPLICATE_REQUIRES_TARGET")
    else:
        if proc["duplicate_of"] is not None:
            raise SchemaValidationError("EVENT_NON_DUPLICATE_MUST_HAVE_NULL_TARGET")


def build_event_records(
    provider: str,
    thread: str,
    rows: Sequence[tuple[str, str]],
    *,
    import_batch_id: str,
    source_file: str,
    source_hash: str,
    parser_version: str = "offline-closeout-1.0",
    existing_hashes: dict[str, str] | None = None,
) -> list[dict[str, object]]:
    """Build schema-validated event.schema.json records with content-hash duplicate tracking."""
    seen: dict[str, str] = dict(existing_hashes or {})
    product = PROVIDER_NAMES.get(provider, provider)
    events: list[dict[str, object]] = []
    upper_source_hash = source_hash.upper()

    for idx, (mid, text) in enumerate(rows, start=1):
        if not text:
            continue
        content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest().upper()
        capture_id = f"cap-{provider}-{content_hash[:12].lower()}-{idx}"
        duplicate_of = seen.get(content_hash)
        if duplicate_of is None:
            seen[content_hash] = capture_id
            proc_status = "parsed"
        else:
            proc_status = "duplicate"

        record: dict[str, object] = {
            "schema_version": "1.0",
            "capture_id": capture_id,
            "parent_capture_id": None,
            "import_batch_id": import_batch_id,
            "source": {
                "provider": provider,
                "product": product,
                "account_scope": "local_offline_fixture",
                "session_id": thread,
                "event_id": mid,
                "model": None,
                "capture_method": "explicit_offline_export",
            },
            "event": {
                "timestamp": None,
                "role": "user",
                "type": "user_message",
                "content": text,
            },
            "provenance": {
                "source_file": source_file,
                "source_locator": f"{provider}:{thread}:{mid}",
                "source_hash": upper_source_hash,
                "content_hash": content_hash,
                "parser_version": parser_version,
            },
            "processing": {
                "status": proc_status,
                "duplicate_of": duplicate_of,
                "curator_batch": None,
                "error": None,
            },
        }
        validate_event_record(record)
        events.append(record)
    return events


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def render_reviewed_markdown(
    approved_items: Sequence[dict[str, object]],
    source_fingerprint: str,
    *,
    max_items: int = 5,
) -> bytes:
    """Render user-approved items into local Markdown with dynamic fence escaping."""
    if not approved_items or len(approved_items) > max_items:
        raise ReviewError("EXPORT_COUNT_OUT_OF_RANGE")
    if not isinstance(source_fingerprint, str) or not LOWER_SHA256_RE.fullmatch(source_fingerprint):
        raise ReviewError("INVALID_SOURCE_FINGERPRINT")

    lines = [
        "# 已人工复核候选｜本机离线出件",
        "",
        "仅包含本次明确逐条核对并批准的条目；未自动写入个人档案（USER.md）或正式知识库。",
        "",
        f"来源指纹（SHA-256）：{source_fingerprint}",
        "",
    ]
    for idx, item in enumerate(approved_items, start=1):
        raw = str(item["text"])
        if not raw or len(raw) > 3000:
            raise ReviewError("INVALID_EXPORT_ITEM_TEXT")
        provider = str(item["provider"])
        label = PROVIDER_NAMES.get(provider, provider)
        thread = str(item["thread"])
        mid = str(item["message_id"])
        note = str(item.get("note") or "")
        backtick_runs = [len(m) for m in re.findall(r"`+", raw)]
        fence = "`" * max(3, 1 + max(backtick_runs, default=0))
        lines.extend(
            [
                f"## 核准条目 {idx}",
                f"出处：{label} · 会话 {thread} · 消息 {mid} · 指纹 {str(item['fingerprint'])[:16]}",
            ]
        )
        if note:
            lines.append(f"人工备注：{note}")
        lines.extend(["", fence, raw, fence, ""])
    return "\n".join(lines).encode("utf-8")


def _atomic_write_no_overwrite(out_dir: Path, filename: str, content: bytes) -> tuple[Path, bool]:
    """Write content via temp file + fsync + readback; never overwrite conflicting file."""
    target = out_dir / filename
    if target.resolve() != target:
        raise ReviewError("EXPORT_LOCATION")

    def matches_existing() -> bool:
        if target.resolve() != target or not target.is_file():
            raise ReviewError("EXPORT_CONFLICT")
        if target.stat().st_size != len(content) or target.read_bytes() != content:
            raise ReviewError("EXPORT_CONFLICT")
        return True

    if os.path.lexists(target):
        matches_existing()
        return target, False

    tmp = out_dir / f".pending-{secrets.token_hex(12)}.tmp"
    try:
        with tmp.open("xb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if tmp.read_bytes() != content:
            raise ReviewError("EXPORT_READBACK_MISMATCH")
        try:
            os.link(tmp, target)
            tmp.unlink()
        except FileExistsError:
            matches_existing()
            return target, False
        except OSError:
            # Fallback for filesystems without hardlink support: check existence then rename on Windows.
            if os.path.lexists(target):
                matches_existing()
                return target, False
            if os.name != "nt":
                raise
            try:
                os.rename(tmp, target)
            except FileExistsError:
                matches_existing()
                return target, False
        matches_existing()
        return target, True
    finally:
        if tmp.exists():
            tmp.unlink()


class HumanReviewSession:
    """Headless human review controller requiring explicit inspection before decision/export.

    Never modifies USER.md or any Vault; decisions stay in the isolated SQLite DB and
    optional non-overwriting local review exports under an explicitly approved directory.
    """

    def __init__(
        self,
        allowed_root: str | os.PathLike[str],
        db_path: str | os.PathLike[str],
    ) -> None:
        self.allowed_root = Path(allowed_root)
        self.db_path = ensure_safe_db_path(self.allowed_root, db_path, must_exist=True)
        self._inspected: set[str] = set()

    def list_pending(self) -> list[dict[str, object]]:
        return pending(self.db_path, allowed_root=self.allowed_root, include_decided=False)

    def grouped_view(self) -> dict[str, list[dict[str, object]]]:
        return make_view(self.list_pending())

    def inspect(self, fingerprint: str) -> dict[str, object]:
        """Inspect verbatim text and native provenance before allowing a review decision."""
        rows = pending(self.db_path, allowed_root=self.allowed_root, include_decided=True)
        match = next((r for r in rows if r["fingerprint"] == fingerprint), None)
        if match is None:
            raise ReviewError("CANDIDATE_NOT_FOUND")
        self._inspected.add(fingerprint)
        return dict(match)

    def decide(
        self,
        fingerprint: str,
        decision: str,
        *,
        note: str = "",
        decided_at: str | None = None,
    ) -> dict[str, object]:
        """Record an explicit human decision after the item has been inspected."""
        if decision not in HUMAN_DECISIONS:
            raise ReviewError("INVALID_HUMAN_DECISION")
        if fingerprint not in self._inspected:
            raise ReviewError("INSPECTION_REQUIRED")
        if not isinstance(note, str) or len(note) > 500:
            raise ReviewError("INVALID_REVIEW_NOTE")
        stamp = decided_at or _utc_now_iso()
        if not ISO_DATETIME_RE.fullmatch(stamp):
            raise ReviewError("INVALID_DECIDED_AT")

        with closing(_open(self.db_path, create=False, allowed_root=self.allowed_root)) as cx, cx:
            exists = cx.execute(
                "SELECT provider, thread, message_id, text, status FROM candidate WHERE fingerprint=?",
                (fingerprint,),
            ).fetchone()
            if exists is None:
                raise ReviewError("CANDIDATE_NOT_FOUND")
            cx.execute(
                "INSERT INTO review_decision(fingerprint, decision, note, decided_at, exported) "
                "VALUES (?,?,?,?,0) "
                "ON CONFLICT(fingerprint) DO UPDATE SET decision=excluded.decision, "
                "note=excluded.note, decided_at=excluded.decided_at",
                (fingerprint, decision, note, stamp),
            )
            return {
                "fingerprint": fingerprint,
                "provider": exists["provider"],
                "thread": exists["thread"],
                "message_id": exists["message_id"],
                "decision": decision,
                "note": note,
                "decided_at": stamp,
            }

    def approved_items(self) -> list[dict[str, object]]:
        rows = pending(self.db_path, allowed_root=self.allowed_root, include_decided=True)
        return [r for r in rows if r.get("decision") == "approved"]

    def build_approved_candidates(
        self,
        *,
        source_path_map: dict[tuple[str, str], str] | None = None,
        candidate_type: str = "preference",
        sensitivity: str = "internal",
        created_at: str | None = None,
    ) -> list[dict[str, object]]:
        """Build schema-validated candidate.schema.json records for approved items only."""
        approved = self.approved_items()
        records: list[dict[str, object]] = []
        for item in approved:
            fp = str(item["fingerprint"])
            provider = str(item["provider"])
            thread = str(item["thread"])
            mid = str(item["message_id"])
            src_path = (
                source_path_map.get((provider, thread))
                if source_path_map
                else f"offline://{provider}/{thread}#{mid}"
            )
            if not src_path:
                src_path = f"offline://{provider}/{thread}#{mid}"
            rec: dict[str, object] = {
                "id": f"cand-{fp[:16]}",
                "created_at": created_at or str(item.get("decided_at") or _utc_now_iso()),
                "type": candidate_type,
                "content": str(item["text"]),
                "source": {
                    "path": src_path,
                    "quote": str(item["text"]),
                    "sha256": fp,
                    "capture_id": f"{provider}:{thread}:{mid}",
                },
                "assertion": "user_explicit",
                "verification": "confirmed",
                "sensitivity": sensitivity,
                "status": "approved",
                "proposed_target": None,
                "review_due": None,
                "decision": str(item.get("note") or "human_approved_offline"),
            }
            validate_candidate_record(rec)
            records.append(rec)
        return records

    def export_approved_batch(
        self,
        export_root: str | os.PathLike[str],
        *,
        source_fingerprint: str,
        source_path_map: dict[tuple[str, str], str] | None = None,
        candidate_type: str = "preference",
        sensitivity: str = "internal",
        created_at: str | None = None,
        max_items: int = 5,
    ) -> dict[str, object]:
        """Export approved candidates to an isolated directory without overwriting existing files."""
        out_root = ensure_within_root(self.allowed_root, export_root, must_exist=False, allow_dir=True)
        out_root.mkdir(parents=False, exist_ok=True)
        out_root = ensure_within_root(self.allowed_root, out_root, must_exist=True, allow_dir=True)

        approved = self.approved_items()
        if not approved:
            raise ReviewError("NO_APPROVED_CANDIDATES")
        if len(approved) > max_items:
            raise ReviewError("EXPORT_COUNT_OUT_OF_RANGE")

        md_bytes = render_reviewed_markdown(approved, source_fingerprint, max_items=max_items)
        candidates = self.build_approved_candidates(
            source_path_map=source_path_map,
            candidate_type=candidate_type,
            sensitivity=sensitivity,
            created_at=created_at,
        )
        json_bytes = (
            json.dumps(
                {
                    "scope": "offline_human_reviewed_only",
                    "vault_written": False,
                    "source_sha256": source_fingerprint,
                    "candidates": candidates,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        ).encode("utf-8")

        tag = hashlib.sha256(md_bytes).hexdigest()[:24]
        md_path, md_written = _atomic_write_no_overwrite(out_root, f"reviewed-{tag}.md", md_bytes)
        json_path, json_written = _atomic_write_no_overwrite(out_root, f"reviewed-{tag}.json", json_bytes)

        with closing(_open(self.db_path, create=False, allowed_root=self.allowed_root)) as cx, cx:
            for item in approved:
                cx.execute(
                    "UPDATE review_decision SET exported=1 WHERE fingerprint=?",
                    (item["fingerprint"],),
                )

        return {
            "markdown_path": str(md_path),
            "markdown_written": md_written,
            "json_path": str(json_path),
            "json_written": json_written,
            "exported_count": len(approved),
            "vault_written": False,
        }
