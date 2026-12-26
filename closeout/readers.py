"""Offline three-client verbatim readers and explicit synthetic export importer.


Exclusions enforced:
- No default home-directory or client-session discovery.
- No Node.js or external zstd subprocesses (.zstd files are explicitly rejected).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
from typing import Callable, Sequence
from zipfile import BadZipFile, ZipFile

from .boundaries import ensure_within_root

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 20000
MAX_CONTENT = 500000
WIRE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,159}")
STAMPTEXT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", re.ASCII)

EXPORT_MAX_BYTES = 2 * 1024 * 1024
EXPORT_MAX_MEMBERS = 4
EXPORT_MAX_TOTAL = 4 * 1024 * 1024
EXPORT_MAX_CONVERSATIONS = 8


class ExportImportError(ValueError):
    """Raised when an explicitly selected export file fails validation or shifts."""


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate_object_key")
        out[k] = v
    return out


def _nonfinite(_: str) -> None:
    raise ValueError("invalid_json_number")


def _loads(text: str) -> object:
    try:
        return json.loads(text, object_pairs_hook=_unique, parse_constant=_nonfinite)
    except (ValueError, RecursionError):
        raise ValueError("invalid_json") from None


def _dict(x: object) -> dict[str, object]:
    if not isinstance(x, dict):
        raise ValueError("invalid_object")
    return x


def _string(x: object) -> str:
    if not isinstance(x, str) or not x or "\x00" in x:
        raise ValueError("invalid_string")
    try:
        x.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("invalid_string") from None
    return x


def _id(x: object) -> str:
    s = _string(x)
    if len(s) > 512 or any(ord(ch) <= 32 or ord(ch) == 127 for ch in s):
        raise ValueError("invalid_id")
    return s


def _parts(parts: object) -> str:
    if not isinstance(parts, list) or not parts or len(parts) > 256:
        raise ValueError("invalid_message_parts")
    texts: list[str] = []
    for part in parts:
        part_d = _dict(part)
        if part_d.get("type") != "text":
            raise ValueError("unsupported_message_part")
        texts.append(_string(part_d.get("text")))
    out = "".join(texts)
    if not out.strip() or len(out) > MAX_CONTENT:
        raise ValueError("invalid_message_text")
    return out


def _jsonl(text: str) -> list[dict[str, object]]:
    if text.endswith("\n"):
        text = text[:-1]
    rows = text.split("\n")
    if len(rows) > MAX_ROWS:
        raise ValueError("too_many_records")
    return [_dict(_loads(line)) for line in rows]


def _ordered_number(value: object, last: int) -> int:
    if type(value) is not int or value < 0 or value > 2**53 - 1 or value <= last:
        raise ValueError("duplicated_or_unordered_record")
    return value


def _codex(_: str, text: str) -> list[tuple[str, str]]:
    container = _dict(_loads(text))
    if container.get("nextCursor") is not None:
        raise ValueError("incomplete_or_unknown_page")
    records = container.get("data")
    if not isinstance(records, list) or len(records) > MAX_ROWS:
        raise ValueError("invalid_records")
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for row in records:
        row_d = _dict(row)
        id_ = _id(row_d.get("id"))
        if WIRE_ID.fullmatch(id_) is None:
            raise ValueError("invalid_message_id")
        if id_ in seen:
            raise ValueError("duplicate_record")
        seen.add(id_)
        if _string(row_d.get("type")) == "userMessage":
            out.append((id_, _parts(row_d.get("content"))))
    return out


def _agy(_: str, text: str, *, strict_native=False) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    last = -1
    begin = re.compile(r"\A<USER_REQUEST>\r?\n")
    end = re.compile(r"\r?\n(?:\r?\n)?</USER_REQUEST>(?=\r?\n|\Z)")
    for row in _jsonl(text):
        last = _ordered_number(row.get("step_index"), last)
        if _string(row.get("type")) != "USER_INPUT":
            continue
        source = _string(row.get("source"))
        status = _string(row.get("status"))
        if source != "USER_EXPLICIT":
            continue
        if status != "DONE":
            raise ValueError("unfinished_explicit_user_input")
        if strict_native:
            _require_text_only(row)
        stamp = _id(row.get("created_at"))
        if STAMPTEXT.fullmatch(stamp) is None:
            raise ValueError("invalid_step_time")
        try:
            date = datetime.fromisoformat(stamp)
        except ValueError:
            raise ValueError("invalid_step_time") from None
        if date.tzinfo is None:
            raise ValueError("invalid_step_time")
        raw = _string(row.get("content"))
        head = begin.match(raw)
        ends = list(end.finditer(raw))
        if not head or len(ends) != 1 or ends[0].start() < head.end():
            raise ValueError("ambiguous_user_request")
        if strict_native:
            suffix = raw[ends[0].end():]
            if suffix.strip() and not re.fullmatch(r"\r?\n<SYSTEM_METADATA>\r?\n[\s\S]*?\r?\n</SYSTEM_METADATA>\s*", suffix):
                raise ValueError("UNKNOWN_USER_WRAPPER_SUFFIX")
        body = raw[head.end() : ends[0].start()]
        if not body.strip() or len(body) > MAX_CONTENT:
            raise ValueError("invalid_message_text")
        if body.strip() != "/compact":
            key = f"{last}:{stamp}".replace("+", "_")
            if WIRE_ID.fullmatch(key) is None:
                raise ValueError("invalid_message_id")
            out.append((key, body))
    return out


def _dsh(thread_id: str, text: str, *, strict_native=False) -> list[tuple[str, str]]:
    parsed = _jsonl(text)
    if not parsed:
        raise ValueError("session_header_mismatch")
    header, *rows = parsed
    ids = [header[k] for k in ("id", "sessionId") if k in header]
    if header.get("type") != "session" or not ids or any(_id(x) != thread_id for x in ids):
        raise ValueError("session_header_mismatch")
    out: list[tuple[str, str]] = []
    last = -1
    for row in rows:
        if strict_native and row.get("type") == "session":
            raise ValueError("DUPLICATE_SESSION_HEADER")
        last = _ordered_number(row.get("seq"), last)
        if _string(row.get("type")) != "user/message":
            continue
        payload = _dict(row.get("data"))
        kind = _string(_dict(payload.get("source")).get("kind"))
        if kind == "user":
            if strict_native:
                _require_text_only(row, payload)
            out.append((str(last), _parts(payload.get("content"))))
    return out


def parse(provider: str, thread_id: str, data: bytes, *, max_bytes: int = MAX_BYTES,
          strict_native: bool = False) -> list[tuple[str, str]]:
    """Return (native message identity, verbatim text) in source order."""
    _id(thread_id)
    if not isinstance(provider, str) or provider not in ("codex", "agy", "dsh"):
        raise ValueError("unknown_provider")
    if not isinstance(data, bytes) or not data or type(max_bytes) is not int or not MAX_BYTES <= max_bytes <= 64 * 1024 * 1024 or len(data) > max_bytes:
        raise ValueError("invalid_input_size")
    try:
        text = data.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        raise ValueError("invalid_utf8") from None
    if type(strict_native) is not bool:
        raise ValueError("INVALID_NATIVE_MODE")
    if strict_native:
        if provider == "codex":
            return _codex_rollout_native(thread_id, text)
        if not text.endswith("\n"):
            raise ValueError("INCOMPLETE_NATIVE_JSONL")
        return {"agy": _agy, "dsh": _dsh}[provider](thread_id, text, strict_native=True)
    return {"codex": _codex, "agy": _agy, "dsh": _dsh}[provider](thread_id, text)


def codex_native_page(response: dict[str, object]) -> list[tuple[str, str]]:
    """Adapt verified App Server payload {data:[{turnId,item}],nextCursor:None}."""
    if not isinstance(response, dict) or "nextCursor" not in response or response["nextCursor"] is not None:
        raise ValueError("UNVERIFIED_NATIVE_PAGE")
    rows = response.get("data")
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise ValueError("INVALID_NATIVE_PAGE")
    items: list[dict[str, object]] = []
    for obj in rows:
        if not isinstance(obj, dict):
            raise ValueError("INVALID_NATIVE_ITEM")
        turn_id = obj.get("turnId")
        item = obj.get("item")
        if (
            not isinstance(turn_id, str)
            or not WIRE_ID.fullmatch(turn_id)
            or not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or not WIRE_ID.fullmatch(item["id"])
        ):
            raise ValueError("INVALID_NATIVE_ITEM")
        mid = f"{turn_id}:{item['id']}"
        if not WIRE_ID.fullmatch(mid):
            raise ValueError("INVALID_NATIVE_ITEM")
        items.append(dict(item, id=mid))
    return parse("codex", "isolated", json.dumps({"data": items, "nextCursor": None}).encode("utf-8"))


# Native desktop mode is deliberately narrower than the legacy explicit export
# importer below. Model-facing response_item role=user may be injected system
# context (AGENTS, environment, compaction), not a human-authored message.
_MEDIA_KEYS = frozenset(("images","local_images","attachments","audio","video","files",
                        "media","is_audio","voice_mode_message","text_elements",
                        "content_parts","file_attachments","image","image_url",
                        "input_image","input_audio","audio_url","attachment"))


def _require_text_only(*objects):
    for obj in objects:
        if not isinstance(obj, dict):
            raise ValueError("INVALID_USER_ORIGIN")
        metadata = obj.get("metadata")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("INVALID_USER_METADATA")
        for part in (obj, metadata or {}):
            for key in _MEDIA_KEYS:
                if key in part and part[key] not in (None, False, [], {}):
                    raise ValueError("UNSUPPORTED_NATIVE_MULTIMEDIA")


def _codex_rollout_native(thread_id, text):
    _id(thread_id)
    if not text.endswith("\n"):
        raise ValueError("INCOMPLETE_NATIVE_JSONL")
    records = _jsonl(text)
    if not records or records[0].get("type") != "session_meta":
        raise ValueError("SESSION_HEADER_MISMATCH")
    head = _dict(records[0].get("payload"))
    if _id(head.get("id")) != thread_id:
        raise ValueError("SESSION_HEADER_MISMATCH")
    out = []
    user_response_seen = False
    for idx, row in enumerate(records[1:], 2):
        typ = _string(row.get("type"))
        if typ == "session_meta":
            raise ValueError("DUPLICATE_SESSION_HEADER")
        if typ not in ("event_msg", "response_item", "turn_context", "compacted"):
            raise ValueError("UNKNOWN_NATIVE_RECORD_TYPE")
        payload = _dict(row.get("payload"))
        if typ in ("turn_context", "compacted"):
            continue
        kind = _string(payload.get("type"))
        if typ == "event_msg":
            if kind != "user_message":
                if "user" in kind.casefold() or payload.get("role") == "user":
                    raise ValueError("UNVERIFIED_NATIVE_USER_EVENT")
                continue
            _require_text_only(row, payload)
            allowed = {"type","message","metadata","id","message_id","turn_id","timestamp"} | _MEDIA_KEYS
            if set(payload) - allowed:
                raise ValueError("UNKNOWN_NATIVE_USER_EVENT_FIELDS")
            msg = _string(payload.get("message"))
            if not msg.strip() or len(msg) > MAX_CONTENT:
                raise ValueError("INVALID_MESSAGE_TEXT")
            # Native line identity, not content identity: two independently
            # emitted identical user events are TWO original messages.
            out.append((f"msg:{idx}", msg))
        elif payload.get("role") == "user":
            if kind != "message":
                raise ValueError("UNVERIFIED_NATIVE_USER_RESPONSE")
            _require_text_only(row, payload)
            # Validate user-facing representations, including all parts. A
            # nearest response matching an event need not be emitted again.
            # Unpaired representations are not independently user provenance.
            parts = payload.get("content")
            if not isinstance(parts, list) or not parts or len(parts) > 256:
                raise ValueError("INVALID_MESSAGE_PARTS")
            size = 0
            for item in parts:
                part = _dict(item)
                _require_text_only(part)
                if part.get("type") not in ("input_text", "text"):
                    raise ValueError("UNSUPPORTED_NATIVE_MULTIMEDIA")
                size += len(_string(part.get("text")))
                if size > MAX_CONTENT:
                    raise ValueError("INVALID_MESSAGE_TEXT")
            user_response_seen = True
    if user_response_seen and not out:
        raise ValueError("NO_VERIFIED_NATIVE_USER_EVENT")
    return out


def parse_codex_rollout(data: bytes, *, max_bytes: int = MAX_BYTES,
                        thread_id: str | None = None, strict_native: bool = False) -> list[tuple[str, str]]:
    """Legacy explicit rollout importer by default; strict desktop mode binds native identity."""
    if not isinstance(data, bytes) or not data or type(max_bytes) is not int or not MAX_BYTES <= max_bytes <= 64 * 1024 * 1024 or len(data) > max_bytes:
        raise ValueError("invalid_input_size")
    try:
        text = data.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        raise ValueError("invalid_utf8") from None

    if type(strict_native) is not bool:
        raise ValueError("INVALID_NATIVE_MODE")
    if strict_native:
        if thread_id is None:
            raise ValueError("EXPLICIT_NATIVE_THREAD_REQUIRED")
        return _codex_rollout_native(thread_id, text)
    raw_lines = text.splitlines()
    if len(raw_lines) > MAX_ROWS:
        raise ValueError("too_many_records")

    rows: list[tuple[str, str]] = []
    for idx, raw_line in enumerate(raw_lines, start=1):
        line = raw_line.strip()
        if not line:
            continue
        obj = _dict(_loads(line))
        typ = obj.get("type")
        payload = obj.get("payload")
        if payload is None:
            payload = {}
        elif not isinstance(payload, dict):
            raise ValueError("invalid_payload")
        if typ == "response_item" and payload.get("type") == "message" and payload.get("role") == "user":
            parts = payload.get("content") or []
            if not isinstance(parts, list):
                raise ValueError("invalid_message_parts")
            texts = [
                p.get("text", "")
                for p in parts
                if isinstance(p, dict)
                and p.get("type") in ("input_text", "text")
                and isinstance(p.get("text"), str)
            ]
            body = "".join(texts)
            if len(body) > MAX_CONTENT:
                raise ValueError("invalid_message_text")
            if body.strip() and not body.lstrip().startswith("<"):
                rows.append((f"line:{idx}", body))
        elif typ == "event_msg" and payload.get("type") == "user_message":
            msg = payload.get("message")
            if isinstance(msg, str) and msg.strip():
                if len(msg) > MAX_CONTENT:
                    raise ValueError("invalid_message_text")
                rows.append((f"msg:{idx}", msg))

    deduped: list[tuple[str, str]] = []
    for mid, body in rows:
        if deduped and deduped[-1][1] == body:
            continue
        deduped.append((mid, body))
    return deduped


def read_client_export_file(
    allowed_root: str | os.PathLike[str],
    file_path: str | os.PathLike[str],
    provider: str,
    thread_id: str,
    *,
    fmt: str = "auto",
) -> tuple[list[tuple[str, str]], str]:
    """Read an explicitly selected client export file inside allowed_root.

    Returns (rows, uppercase_sha256_of_file).
    """
    target = ensure_within_root(allowed_root, file_path, must_exist=True, allow_dir=False)
    if target.suffix.casefold() in (".zstd", ".zst"):
        raise ValueError("UNSUPPORTED_ZSTD_OFFLINE")
    with target.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if not data or len(data) > MAX_BYTES:
        raise ValueError("invalid_input_size")
    digest = sha256(data).hexdigest().upper()
    if provider == "codex" and (fmt == "rollout" or (fmt == "auto" and target.suffix.casefold() == ".jsonl")):
        _id(thread_id)
        return parse_codex_rollout(data), digest
    return parse(provider, thread_id, data), digest


# --- Explicit selected conversation archive importer ---


def _stop_if(cancel: Callable[[], bool]) -> None:
    if cancel():
        raise ExportImportError("CANCELLED")


def _bounded(stream, limit: int, cancel: Callable[[], bool]) -> bytes:
    _stop_if(cancel)
    result = stream.read(limit + 1)
    _stop_if(cancel)
    if len(result) > limit:
        raise ExportImportError("SIZE_LIMIT")
    return result


def _export_no_dupes(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in pairs:
        if key in out:
            raise ExportImportError("DUPLICATE_JSON_KEY")
        out[key] = value
    return out


def _export_no_nonfinite(_: str) -> None:
    raise ExportImportError("UNSUPPORTED_JSON_VALUE")


@dataclass(frozen=True)
class ExportSource:
    path: Path = field(repr=False)
    digest: str
    limits: tuple[int, int, int, int] = field(repr=False)
    member: str | None = field(repr=False)


def _check_export_path(
    allowed_root: str | os.PathLike[str],
    file_path: str | os.PathLike[str],
) -> Path:
    target = ensure_within_root(allowed_root, file_path, must_exist=True, allow_dir=False)
    if target.suffix.casefold() not in (".json", ".zip"):
        raise ExportImportError("ONLY_JSON_OR_ZIP_EXPORT_SUPPORTED")
    return target


def _load_export_data(
    path: Path,
    limits: tuple[int, int, int, int],
    cancel: Callable[[], bool],
    expected: str | None = None,
) -> tuple[str, str | None, dict[str, dict[str, object]]]:
    max_bytes, max_members, max_total, max_conversations = limits
    try:
        with path.open("rb") as fp:
            raw = _bounded(fp, max_bytes, cancel)
        digest = sha256(raw).hexdigest()
        if expected is not None and digest != expected:
            raise ExportImportError("SOURCE_CHANGED")
        member: str | None = None
        if path.suffix.casefold() == ".zip":
            with ZipFile(BytesIO(raw)) as zf:
                members = zf.infolist()
                if len(members) > max_members:
                    raise ExportImportError("MEMBER_COUNT_LIMIT")
                seen_names: set[str] = set()
                total_declared = 0
                matches = []
                for info in members:
                    name = info.filename
                    pp = PurePosixPath(name)
                    key = name.casefold().rstrip("/")
                    if (
                        not key
                        or key in seen_names
                        or pp.is_absolute()
                        or ".." in pp.parts
                        or "\\" in name
                        or ":" in name
                        or (info.flag_bits & 1)
                        or stat.S_ISLNK(info.external_attr >> 16)
                    ):
                        raise ExportImportError("UNSAFE_ZIP_MEMBER")
                    seen_names.add(key)
                    total_declared += info.file_size
                    if (
                        not info.is_dir()
                        and pp.name.casefold().startswith("conversations")
                        and name.casefold().endswith(".json")
                    ):
                        matches.append(info)
                if total_declared > max_total:
                    raise ExportImportError("ZIP_TOTAL_LIMIT")
                if len(matches) != 1 or matches[0].filename != "conversations.json":
                    raise ExportImportError("ONLY_ONE_CONVERSATIONS_JSON_SUPPORTED")
                chosen = matches[0]
                if chosen.file_size > max_bytes:
                    raise ExportImportError("MEMBER_SIZE_LIMIT")
                with zf.open(chosen, "r") as handle:
                    raw = _bounded(handle, max_bytes, cancel)
                if len(raw) != chosen.file_size:
                    raise ExportImportError("MEMBER_SIZE_MISMATCH")
                member = chosen.filename
        _stop_if(cancel)
        rows = json.loads(
            raw.decode("utf-8-sig"),
            object_pairs_hook=_export_no_dupes,
            parse_constant=_export_no_nonfinite,
        )
    except ExportImportError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError, BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise ExportImportError("UNREADABLE_OR_UNSUPPORTED_SOURCE") from exc

    if not isinstance(rows, list) or not rows:
        raise ExportImportError("UNSUPPORTED_ROOT_OR_EMPTY_SOURCE")
    if len(rows) > max_conversations:
        raise ExportImportError("CONVERSATION_COUNT_LIMIT")
    data: dict[str, dict[str, object]] = {}
    for row in rows:
        _stop_if(cancel)
        if not isinstance(row, dict):
            raise ExportImportError("INVALID_CONVERSATION_METADATA")
        key = row.get("id")
        mapping = row.get("mapping")
        if not isinstance(key, str) or not key or key in data or not isinstance(mapping, dict):
            raise ExportImportError("INVALID_OR_DUPLICATE_CONVERSATION_ID")
        data[key] = row
    return digest, member, data


def inspect_export(
    allowed_root: str | os.PathLike[str],
    file_path: str | os.PathLike[str],
    *,
    max_bytes: int = EXPORT_MAX_BYTES,
    max_members: int = EXPORT_MAX_MEMBERS,
    max_total: int = EXPORT_MAX_TOTAL,
    max_conversations: int = EXPORT_MAX_CONVERSATIONS,
    cancel: Callable[[], bool] = lambda: False,
) -> ExportSource:
    """Bind an explicitly selected JSON or ZIP conversation export inside allowed_root."""
    limits = (max_bytes, max_members, max_total, max_conversations)
    if any(type(x) is not int or x <= 0 for x in limits):
        raise ExportImportError("INVALID_LIMIT")
    caps = (EXPORT_MAX_BYTES, EXPORT_MAX_MEMBERS, EXPORT_MAX_TOTAL, EXPORT_MAX_CONVERSATIONS)
    if any(x > cap for x, cap in zip(limits, caps)):
        raise ExportImportError("EXCEEDS_OFFLINE_EXPORT_LIMIT")
    target = _check_export_path(allowed_root, file_path)
    digest, member, _ = _load_export_data(target, limits, cancel)
    return ExportSource(target, digest, limits, member)


def _reopen_export(
    allowed_root: str | os.PathLike[str],
    source: ExportSource,
    cancel: Callable[[], bool],
) -> dict[str, dict[str, object]]:
    target = _check_export_path(allowed_root, source.path)
    digest, member, data = _load_export_data(target, source.limits, cancel, expected=source.digest)
    if member != source.member or digest != source.digest:
        raise ExportImportError("SOURCE_CHANGED")
    return data


def list_export_conversations(
    allowed_root: str | os.PathLike[str],
    source: ExportSource,
    *,
    cancel: Callable[[], bool] = lambda: False,
) -> list[tuple[str, int, str]]:
    """Return [(conversation_id, node_count, safe_title)] without exposing message bodies."""
    data = _reopen_export(allowed_root, source, cancel)
    out: list[tuple[str, int, str]] = []
    for key, row in data.items():
        raw_title = row.get("title")
        title = (
            "".join(ch if ch.isprintable() else " " for ch in raw_title).strip()[:80]
            if isinstance(raw_title, str) and raw_title.strip()
            else "未命名"
        )
        mapping = row["mapping"]
        assert isinstance(mapping, dict)
        out.append((key, len(mapping), title))
    return out


def _has_attachment(msg: dict[str, object]) -> bool:
    meta = msg.get("metadata")
    if not isinstance(meta, dict):
        return False
    for key in ("attachments", "audio", "is_audio", "voice_mode_message"):
        val = meta.get(key)
        if isinstance(val, list):
            if val:
                return True
        elif val not in (None, False):
            return True
    return False


def _extract_branch(
    source: ExportSource,
    cid: str,
    row: dict[str, object],
    cancel: Callable[[], bool],
) -> list[dict[str, object]]:
    mapping = row["mapping"]
    cur = row.get("current_node")
    if not isinstance(mapping, dict) or not isinstance(cur, str) or not cur:
        raise ExportImportError("CURRENT_NODE_INVALID")
    seen: set[str] = set()
    msg_seen: set[str] = set()
    out: list[dict[str, object]] = []
    while cur is not None:
        _stop_if(cancel)
        if not isinstance(cur, str) or cur in seen or cur not in mapping:
            raise ExportImportError("BROKEN_OR_CYCLIC_BRANCH")
        seen.add(cur)
        node = mapping[cur]
        if not isinstance(node, dict) or node.get("id") != cur or "parent" not in node:
            raise ExportImportError("BRANCH_NODE_ID_MISMATCH")
        msg = node.get("message")
        if msg is not None:
            if not isinstance(msg, dict):
                raise ExportImportError("MALFORMED_MESSAGE")
            mid = msg.get("id")
            if not isinstance(mid, str) or not mid or mid in msg_seen:
                raise ExportImportError("INVALID_OR_DUPLICATE_MESSAGE_ID")
            msg_seen.add(mid)
            author = msg.get("author")
            role = author.get("role") if isinstance(author, dict) else None
            if not isinstance(role, str) or not role:
                raise ExportImportError("UNVERIFIED_AUTHOR_ROLE")
            content = msg.get("content")
            if isinstance(content, dict) and content.get("content_type") == "text":
                parts = content.get("parts")
                if not isinstance(parts, list) or any(not isinstance(x, str) for x in parts):
                    raise ExportImportError("MALFORMED_TEXT")
                out.append(
                    {
                        "conversation": cid,
                        "node": cur,
                        "message": mid,
                        "role": role,
                        "text": "\n".join(parts),
                        "has_attachment": _has_attachment(msg),
                        "source_digest": source.digest,
                        "member": source.member,
                        "created_at": msg.get("create_time"),
                    }
                )
        cur = node["parent"]
    return list(reversed(out))


def read_selected_export(
    allowed_root: str | os.PathLike[str],
    source: ExportSource,
    conversation_ids: Sequence[str],
    *,
    cancel: Callable[[], bool] = lambda: False,
) -> list[dict[str, object]]:
    """Read active branches for explicitly selected conversation IDs only."""
    if not isinstance(conversation_ids, (list, tuple)) or not conversation_ids:
        raise ExportImportError("NO_EXPLICIT_SELECTION")
    if any(not isinstance(i, str) or not i for i in conversation_ids):
        raise ExportImportError("NO_EXPLICIT_SELECTION")
    data = _reopen_export(allowed_root, source, cancel)
    if len(conversation_ids) != len(set(conversation_ids)) or any(i not in data for i in conversation_ids):
        raise ExportImportError("INVALID_SELECTION")
    result: list[dict[str, object]] = []
    for cid in conversation_ids:
        result.extend(_extract_branch(source, cid, data[cid], cancel))
    _stop_if(cancel)
    return result


def reopen_export_span(
    allowed_root: str | os.PathLike[str],
    source: ExportSource,
    conversation_ids: Sequence[str],
    cid: str,
    node: str,
    start: int,
    end: int,
    *,
    cancel: Callable[[], bool] = lambda: False,
) -> str:
    """Re-verify source digest and slice an exact original span from a selected conversation."""
    for record in read_selected_export(allowed_root, source, conversation_ids, cancel=cancel):
        if record["conversation"] == cid and record["node"] == node:
            value = str(record["text"])
            if type(start) is int and type(end) is int and 0 <= start < end <= len(value):
                return value[start:end]
            break
    raise ExportImportError("UNVERIFIED_OR_OUT_OF_SCOPE_SPAN")


def export_user_rows(
    allowed_root: str | os.PathLike[str],
    source: ExportSource,
    conversation_id: str,
    *,
    cancel: Callable[[], bool] = lambda: False,
) -> list[tuple[str, str]]:
    """Extract ordered (message_id, verbatim_text) user rows from one selected conversation.

    Skips non-user roles and messages carrying attachments/audio metadata.
    """
    records = read_selected_export(allowed_root, source, [conversation_id], cancel=cancel)
    rows: list[tuple[str, str]] = []
    for rec in records:
        if rec["role"] != "user" or rec["has_attachment"]:
            continue
        mid = str(rec["message"])
        text = str(rec["text"])
        if not WIRE_ID.fullmatch(mid):
            raise ExportImportError("INVALID_MESSAGE_ID")
        rows.append((mid, text))
    return rows
