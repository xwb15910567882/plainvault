"""SQLite-backed incremental bookmark, deduplication, and candidate queue store.


Guarantees:
- Exact closeout trigger required for run().
- Atomic SQLite transactions (BEGIN IMMEDIATE): classifier failures roll back all writes.
- Stale or tampered bookmarks fail hard with STALE_BOOKMARK (never scan history as fallback).
- Cross-thread content deduplication via SHA-256 fingerprint primary key.
- Never writes to USER.md or any Knowledge Vault.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Callable

from .boundaries import ensure_safe_db_path
from .privacy import MAX_SAFE_TEXT_LEN, is_safe_for_screening, p3_safe

PROVIDERS = {"codex", "agy", "dsh", "export"}
TRIGGERS = {"收工", "结束工作", "收工整理个人信息"}
SOURCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,159}\Z")

SCHEMA = """
CREATE TABLE IF NOT EXISTS bookmark(
 provider TEXT NOT NULL,
 thread TEXT NOT NULL,
 anchor TEXT NOT NULL,
 fingerprint TEXT NOT NULL,
 PRIMARY KEY(provider, thread)
);
CREATE TABLE IF NOT EXISTS candidate(
 fingerprint TEXT PRIMARY KEY,
 provider TEXT NOT NULL,
 thread TEXT NOT NULL,
 message_id TEXT NOT NULL,
 text TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('待确认','待核'))
);
CREATE TABLE IF NOT EXISTS receipt(
 provider TEXT NOT NULL,
 thread TEXT NOT NULL,
 anchor TEXT NOT NULL,
 processed INTEGER NOT NULL,
 blocked INTEGER NOT NULL,
 added INTEGER NOT NULL,
 PRIMARY KEY(provider, thread, anchor)
);
CREATE TABLE IF NOT EXISTS review_decision(
 fingerprint TEXT PRIMARY KEY,
 decision TEXT NOT NULL CHECK(decision IN ('approved','rejected','needs_source')),
 note TEXT NOT NULL,
 decided_at TEXT NOT NULL,
 exported INTEGER NOT NULL DEFAULT 0,
 FOREIGN KEY(fingerprint) REFERENCES candidate(fingerprint)
);
"""


EXCLUDED_SCHEMA = """
CREATE TABLE IF NOT EXISTS desktop_excluded(
 provider TEXT NOT NULL, thread TEXT NOT NULL, message_id TEXT NOT NULL,
 fingerprint TEXT NOT NULL, reason TEXT NOT NULL CHECK(reason IN ('privacy','length','selector')),
 state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','recovered','dismissed')),
 PRIMARY KEY(provider,thread,message_id,fingerprint)
);
"""


# Separate tables for opt-in desktop provenance. No raw historical text is
# persisted here; candidate/review/receipt tables retain their original meaning.
DESKTOP_PREFIX_SCHEMA = """
CREATE TABLE IF NOT EXISTS desktop_bookmark_prefix(
 provider TEXT NOT NULL, thread TEXT NOT NULL, anchor TEXT NOT NULL,
 fingerprint TEXT NOT NULL, message_count INTEGER NOT NULL,
 prefix_sha256 TEXT NOT NULL, PRIMARY KEY(provider,thread)
);
"""
DESKTOP_OBSERVATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS desktop_observation(
 provider TEXT NOT NULL, thread TEXT NOT NULL, message_id TEXT NOT NULL,
 fingerprint TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('observed','revisit_required')),
 PRIMARY KEY(provider,thread,message_id,fingerprint)
);
"""
DESKTOP_RECOVERY_SCHEMA = """
CREATE TABLE IF NOT EXISTS desktop_recovery(
 token TEXT PRIMARY KEY, provider TEXT NOT NULL, thread TEXT NOT NULL,
 old_anchor TEXT NOT NULL, old_fingerprint TEXT NOT NULL,
 new_anchor TEXT NOT NULL, new_prefix_sha256 TEXT NOT NULL,
 processed INTEGER NOT NULL, blocked INTEGER NOT NULL, added INTEGER NOT NULL
);
"""


class CloseoutError(ValueError):
    """Raised when closeout preconditions, bookmarks, or inputs fail validation."""


@dataclass(frozen=True)
class Outcome:
    processed: int
    blocked: int
    added: int


@dataclass(frozen=True)
class ScreenSummary:
    processed: int
    blocked: int
    added: int
    skipped_empty: int
    resumed_from: str | None


def _resolve_db_path(
    db: str | os.PathLike[str],
    *,
    create: bool,
    allowed_root: str | os.PathLike[str] | None,
) -> Path:
    if allowed_root is not None:
        return ensure_safe_db_path(allowed_root, db, must_exist=not create)
    path = Path(db).resolve()
    if not create and not path.is_file():
        raise CloseoutError("NO_BOOKMARK")
    return path


def _open(
    db: str | os.PathLike[str],
    *,
    create: bool = False,
    allowed_root: str | os.PathLike[str] | None = None,
) -> sqlite3.Connection:
    path = _resolve_db_path(db, create=create, allowed_root=allowed_root)
    if not create and not path.is_file():
        raise CloseoutError("NO_BOOKMARK")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        if create:
            conn.executescript(SCHEMA)
        else:
            # Ensure review_decision exists when opening existing DBs created by older runs.
            conn.execute(
                "CREATE TABLE IF NOT EXISTS review_decision("
                "fingerprint TEXT PRIMARY KEY,"
                "decision TEXT NOT NULL CHECK(decision IN ('approved','rejected','needs_source')),"
                "note TEXT NOT NULL, decided_at TEXT NOT NULL, exported INTEGER NOT NULL DEFAULT 0)"
            )
        conn.execute("BEGIN IMMEDIATE")
    except BaseException:
        conn.close()
        raise
    return conn


def _fp(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _source(provider: str, thread: str) -> None:
    if provider not in PROVIDERS or not isinstance(thread, str) or not SOURCE.fullmatch(thread):
        raise CloseoutError("BAD_SOURCE")


def _input(rows: list[tuple[str, str]]) -> list[tuple[str, str]]:
    if not isinstance(rows, list) or len(rows) > 10000:
        raise CloseoutError("INVALID_BATCH")
    ids: set[str] = set()
    total = 0
    for row in rows:
        if (
            not isinstance(row, tuple)
            or len(row) != 2
            or not all(isinstance(v, str) for v in row)
            or not SOURCE.fullmatch(row[0])
            or row[0] in ids
        ):
            raise CloseoutError("INVALID_OR_DUPLICATE_MESSAGE")
        ids.add(row[0])
        total += len(row[1].encode("utf-8"))
        if total > 4 * 1024 * 1024:
            raise CloseoutError("BATCH_TOO_LARGE")
    return rows


def enroll(
    db: str | os.PathLike[str],
    provider: str,
    thread: str,
    rows: list[tuple[str, str]],
    anchor: str,
    *,
    allowed_root: str | os.PathLike[str] | None = None,
) -> None:
    """Register initial exact bookmark anchor for a (provider, thread) pair."""
    _source(provider, thread)
    rows = _input(rows)
    text = next((t for i, t in rows if i == anchor), None)
    if text is None:
        raise CloseoutError("INVALID_INITIAL_ANCHOR")
    with closing(_open(db, create=True, allowed_root=allowed_root)) as cx, cx:
        try:
            cx.execute("INSERT INTO bookmark VALUES (?,?,?,?)", (provider, thread, anchor, _fp(text)))
        except sqlite3.IntegrityError as exc:
            raise CloseoutError("ALREADY_ENROLLED") from exc


def get_bookmark(
    db: str | os.PathLike[str],
    provider: str,
    thread: str,
    *,
    allowed_root: str | os.PathLike[str] | None = None,
) -> tuple[str, str] | None:
    """Return (anchor, fingerprint) for (provider, thread) or None if unenrolled."""
    _source(provider, thread)
    path = _resolve_db_path(db, create=True, allowed_root=allowed_root)
    if not path.is_file():
        return None
    with closing(_open(path, create=False, allowed_root=allowed_root)) as cx:
        row = cx.execute(
            "SELECT anchor, fingerprint FROM bookmark WHERE provider=? AND thread=?",
            (provider, thread),
        ).fetchone()
        return (row["anchor"], row["fingerprint"]) if row is not None else None


def run(
    db: str | os.PathLike[str],
    command: str,
    provider: str,
    thread: str,
    rows: list[tuple[str, str]],
    select: Callable,
    *,
    precheck: Callable[[str], bool] = lambda text: True,
    batch: bool = False,
    capture_excluded: bool = False,
    allowed_root: str | os.PathLike[str] | None = None,
) -> Outcome:
    """Accept verified original user rows only. Commit proposals and bookmark atomically."""
    if not isinstance(command, str) or command.strip() not in TRIGGERS:
        raise CloseoutError("EXPLICIT_CLOSEOUT_REQUIRED")
    _source(provider, thread)
    rows = _input(rows)
    with closing(_open(db, create=False, allowed_root=allowed_root)) as cx, cx:
        state = cx.execute(
            "SELECT anchor, fingerprint FROM bookmark WHERE provider=? AND thread=?",
            (provider, thread),
        ).fetchone()
        if state is None:
            raise CloseoutError("NO_BOOKMARK")
        positions = [
            idx
            for idx, (mid, text) in enumerate(rows)
            if mid == state["anchor"] and _fp(text) == state["fingerprint"]
        ]
        if len(positions) != 1:
            raise CloseoutError("STALE_BOOKMARK")
        new = rows[positions[0] + 1 :]
        outcome = _screen_new(
            cx, provider, thread, new, select, precheck=precheck, batch=batch,
            capture_excluded=capture_excluded,
        )
        if new:
            mid, text = new[-1]
            cx.execute(
                "INSERT INTO receipt VALUES (?,?,?,?,?,?)",
                (provider, thread, mid, outcome.processed, outcome.blocked, outcome.added),
            )
            cx.execute(
                "UPDATE bookmark SET anchor=?, fingerprint=? WHERE provider=? AND thread=?",
                (mid, _fp(text), provider, thread),
            )
        return outcome


def _observe_candidate(cx, provider, thread, mid, digest):
    """Preserve distinct source locations without reviving an existing decision."""
    origin = cx.execute(
        "SELECT provider,thread,message_id FROM candidate WHERE fingerprint=?", (digest,),
    ).fetchone()
    if origin is None:
        return
    original = tuple(origin)
    cx.execute(
        "INSERT OR IGNORE INTO desktop_observation VALUES (?,?,?,?,?)",
        (*original, digest, "observed"),
    )
    location = (provider, thread, mid)
    decided = cx.execute(
        "SELECT decision FROM review_decision WHERE fingerprint=?", (digest,),
    ).fetchone()
    state = "revisit_required" if location != original and decided is not None else "observed"
    cx.execute(
        "INSERT OR IGNORE INTO desktop_observation VALUES (?,?,?,?,?)",
        (*location, digest, state),
    )


def _screen_new(cx, provider, thread, new, select, *, precheck, batch,
                capture_excluded, observe=False):
    """Run the same privacy/classification gates inside the caller's transaction."""
    if capture_excluded:
        cx.execute(EXCLUDED_SCHEMA)

    def excluded(mid, text, reason):
        if capture_excluded:
            cx.execute(
                "INSERT OR IGNORE INTO desktop_excluded(provider,thread,message_id,fingerprint,reason) VALUES(?,?,?,?,?)",
                (provider, thread, mid, _fp(text), reason),
            )

    blocked = added = 0
    items: list[tuple[str, str]] = []
    for mid, text in new:
        if not text.strip() or text.strip() in TRIGGERS:
            continue
        if not is_safe_for_screening(text) or not precheck(text):
            blocked += 1
            excluded(mid, text, "length" if len(text) > MAX_SAFE_TEXT_LEN else "privacy")
            continue
        items.append((mid, text))
    decisions = select([t for _, t in items]) if batch and items else [select(t) for _, t in items]
    if not isinstance(decisions, list) or len(decisions) != len(items):
        raise CloseoutError("INVALID_REVIEW_BATCH")
    for (mid, text), decision in zip(items, decisions):
        digest = _fp(text)
        if decision is None:
            excluded(mid, text, "selector")
        else:
            if decision not in ("待确认", "待核"):
                raise CloseoutError("UNSUPPORTED_REVIEW_DECISION")
            wrote = cx.execute(
                "INSERT OR IGNORE INTO candidate VALUES (?,?,?,?,?,?)",
                (digest, provider, thread, mid, text, decision),
            )
            added += wrote.rowcount
        if observe:
            # Even a selector skip is a new observation of an already-known
            # candidate. Never store excluded text in the observation ledger.
            _observe_candidate(cx, provider, thread, mid, digest)
    return Outcome(len(new), blocked, added)


def _prefix_digest(rows: list[tuple[str, str]]) -> str:
    """Unambiguous ordered ID + exact text-SHA256 binding."""
    return _fp(json.dumps(
        [[mid, _fp(text)] for mid, text in rows], separators=(",", ":"),
    ))


def _table_exists(cx, name):
    return cx.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,),
    ).fetchone() is not None


def _desktop_state(cx, provider, thread):
    bm = cx.execute(
        "SELECT anchor,fingerprint FROM bookmark WHERE provider=? AND thread=?",
        (provider, thread),
    ).fetchone()
    proof = None
    if _table_exists(cx, "desktop_bookmark_prefix"):
        proof = cx.execute(
            "SELECT anchor,fingerprint,message_count,prefix_sha256 FROM desktop_bookmark_prefix "
            "WHERE provider=? AND thread=?", (provider, thread),
        ).fetchone()
    return bm, proof


def _verified_position(rows, bm, proof):
    if proof is None:
        raise CloseoutError("UNPROVEN_BOOKMARK")
    count = proof["message_count"]
    if (
        tuple(bm) != (proof["anchor"], proof["fingerprint"])
        or type(count) is not int or not 1 <= count <= len(rows)
        or rows[count - 1][0] != bm["anchor"]
        or _fp(rows[count - 1][1]) != bm["fingerprint"]
        or _prefix_digest(rows[:count]) != proof["prefix_sha256"]
    ):
        raise CloseoutError("STALE_BOOKMARK")
    return count


def _recovery_digest(path, provider, thread, rows, bm, proof):
    # Binds the user's explicit recovery choice to the exact current snapshot,
    # database and old bookmark/proof. This is not a cryptographic owner signature.
    return _fp(json.dumps([
        "desktop-recovery-v1", str(path), provider, thread, list(bm),
        list(proof) if proof is not None else None, len(rows), _prefix_digest(rows),
    ], separators=(",", ":")))


def desktop_recovery_token(db, provider, thread, rows, *, allowed_root=None) -> str:
    """Read-only recovery preview token for a stale/unproven, nonempty selected session.

    The caller must show the user the scope and get explicit consent before
    passing this token to process_incremental. Never use it for automatic rescan.
    """
    _source(provider, thread)
    rows = _input(rows)
    if not rows or any(mid == "START" for mid, _ in rows):
        raise CloseoutError("INVALID_RECOVERY_SNAPSHOT")
    path = _resolve_db_path(db, create=False, allowed_root=allowed_root)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as cx:
        cx.row_factory = sqlite3.Row
        cx.execute("BEGIN")
        bm, proof = _desktop_state(cx, provider, thread)
        if bm is None:
            raise CloseoutError("NO_BOOKMARK")
        try:
            _verified_position(rows, bm, proof)
        except CloseoutError:
            pass
        else:
            raise CloseoutError("RECOVERY_NOT_NEEDED")
        return _recovery_digest(path, provider, thread, rows, bm, proof)


def desktop_observations(db, *, fingerprint=None, allowed_root=None, limit=None) -> list[dict[str, object]]:
    """Return metadata only; by default insertion order, with limit newest first."""
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 1000):
        raise CloseoutError("INVALID_OBSERVATION_LIMIT")
    if fingerprint is not None and (
        not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
    ):
        raise CloseoutError("INVALID_FINGERPRINT")
    path = _resolve_db_path(db, create=True, allowed_root=allowed_root)
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as cx:
        cx.row_factory = sqlite3.Row
        if not _table_exists(cx, "desktop_observation"):
            return []
        sql = "SELECT provider,thread,message_id,fingerprint,state FROM desktop_observation"
        arguments = ()
        if fingerprint is not None:
            sql += " WHERE fingerprint=?"
            arguments = (fingerprint,)
        if limit is None:
            sql += " ORDER BY rowid"
        else:
            sql += " ORDER BY rowid DESC LIMIT ?"
            arguments += (limit,)
        return [dict(row) for row in cx.execute(sql, arguments)]


def _process_desktop(db, provider, thread, rows, select, *, initial_anchor,
                     recovery_token, precheck, batch, capture_excluded, allowed_root):
    if any(mid == "START" for mid, _ in rows):
        raise CloseoutError("INVALID_OR_DUPLICATE_MESSAGE")
    path = _resolve_db_path(db, create=True, allowed_root=allowed_root)
    if not path.is_file() and not rows and initial_anchor is None and recovery_token is None:
        return ScreenSummary(0, 0, 0, 1, None)
    with closing(_open(path, create=True, allowed_root=allowed_root)) as cx, cx:
        # Single transaction: enrollment, candidate/observation writes, proof,
        # and optional recovery consumption either all succeed or all roll back.
        bm, proof = _desktop_state(cx, provider, thread)
        resumed_from = None
        recovered = False
        if bm is None:
            if recovery_token is not None:
                raise CloseoutError("NO_BOOKMARK")
            if proof is not None:
                raise CloseoutError("STALE_BOOKMARK")
            if not rows:
                return ScreenSummary(0, 0, 0, 1, None)
            if initial_anchor is None:
                raise CloseoutError("INITIAL_ANCHOR_REQUIRED")
            if initial_anchor == "START":
                position = 0
                resumed_from = "从头开始"
            else:
                positions = [
                    i + 1 for i, (mid, text) in enumerate(rows[:-1])
                    if mid == initial_anchor and text.strip() in TRIGGERS
                ]
                if len(positions) != 1:
                    raise CloseoutError("INVALID_INITIAL_ANCHOR")
                position = positions[0]
                resumed_from = f"第 {position} 条（明确选择历史收工锚）"
        else:
            if initial_anchor is not None:
                raise CloseoutError("INITIAL_ANCHOR_NOT_APPLICABLE")
            try:
                position = _verified_position(rows, bm, proof)
            except CloseoutError:
                if recovery_token is None:
                    raise
                if not rows:
                    raise CloseoutError("INVALID_RECOVERY_SNAPSHOT")
                if recovery_token != _recovery_digest(path, provider, thread, rows, bm, proof):
                    raise CloseoutError("INVALID_RECOVERY_TOKEN")
                recovered = True
                position = 0
                resumed_from = "明确授权回补本会话"
            else:
                if recovery_token is not None:
                    raise CloseoutError("RECOVERY_NOT_NEEDED")
        if position == len(rows):
            return ScreenSummary(0, 0, 0, 1, resumed_from)
        for schema in (DESKTOP_PREFIX_SCHEMA, DESKTOP_OBSERVATION_SCHEMA, DESKTOP_RECOVERY_SCHEMA):
            cx.execute(schema)
        if recovered and cx.execute(
            "SELECT 1 FROM desktop_recovery WHERE token=?", (recovery_token,),
        ).fetchone() is not None:
            raise CloseoutError("INVALID_RECOVERY_TOKEN")
        new = rows[position:]
        outcome = _screen_new(
            cx, provider, thread, new, select, precheck=precheck, batch=batch,
            capture_excluded=capture_excluded, observe=True,
        )
        mid, text = rows[-1]
        digest = _fp(text)
        prefix = _prefix_digest(rows)
        # Recovery can revisit an old anchor; preserve its original receipt,
        # and store the distinct recovery outcome below.
        cx.execute(
            "INSERT OR IGNORE INTO receipt VALUES (?,?,?,?,?,?)",
            (provider, thread, mid, outcome.processed, outcome.blocked, outcome.added),
        )
        cx.execute(
            "INSERT INTO bookmark VALUES (?,?,?,?) ON CONFLICT(provider,thread) DO UPDATE SET "
            "anchor=excluded.anchor,fingerprint=excluded.fingerprint",
            (provider, thread, mid, digest),
        )
        cx.execute(
            "INSERT INTO desktop_bookmark_prefix VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(provider,thread) DO UPDATE SET anchor=excluded.anchor,"
            "fingerprint=excluded.fingerprint,message_count=excluded.message_count,"
            "prefix_sha256=excluded.prefix_sha256",
            (provider, thread, mid, digest, len(rows), prefix),
        )
        if recovered:
            cx.execute(
                "INSERT INTO desktop_recovery VALUES (?,?,?,?,?,?,?,?,?,?)",
                (recovery_token, provider, thread, bm["anchor"], bm["fingerprint"], mid, prefix,
                 outcome.processed, outcome.blocked, outcome.added),
            )
        return ScreenSummary(outcome.processed, outcome.blocked, outcome.added, 0, resumed_from)


def _last_trigger_index(rows: list[tuple[str, str]]) -> int | None:
    for idx in range(len(rows) - 1, -1, -1):
        if rows[idx][1].strip() in TRIGGERS:
            return idx
    return None


def process_incremental(
    db: str | os.PathLike[str],
    provider: str,
    thread: str,
    rows: list[tuple[str, str]],
    select: Callable,
    *,
    smart_resume: bool = True,
    desktop_mode: bool = False,
    initial_anchor: str | None = None,
    recovery_token: str | None = None,
    precheck: Callable[[str], bool] = p3_safe,
    batch: bool = True,
    capture_excluded: bool = False,
    allowed_root: str | os.PathLike[str] | None = None,
) -> ScreenSummary:
    """Screen a selected session.

    Legacy callers preserve smart-resume. Opt-in desktop callers require an
    explicit initial choice and strict ordered prefix proof, never auto-rescan.
    """
    _source(provider, thread)
    rows = _input(rows)
    if desktop_mode:
        return _process_desktop(
            db, provider, thread, rows, select, initial_anchor=initial_anchor,
            recovery_token=recovery_token, precheck=precheck, batch=batch,
            capture_excluded=capture_excluded, allowed_root=allowed_root,
        )
    if initial_anchor is not None or recovery_token is not None:
        raise CloseoutError("DESKTOP_MODE_REQUIRED")
    if not rows:
        return ScreenSummary(0, 0, 0, 1, None)

    bm = get_bookmark(db, provider, thread, allowed_root=allowed_root)
    resumed_from: str | None = None

    if bm is None:
        if smart_resume:
            trig_idx = _last_trigger_index(rows)
            if trig_idx is not None:
                anchor_id = rows[trig_idx][0]
                enroll(db, provider, thread, rows, anchor_id, allowed_root=allowed_root)
                resumed_from = f"第 {trig_idx + 1} 条（上次收工）"
                if trig_idx == len(rows) - 1:
                    return ScreenSummary(0, 0, 0, 1, resumed_from)
            else:
                enroll(db, provider, thread, [("START", "")], "START", allowed_root=allowed_root)
                resumed_from = "从头开始"
        else:
            enroll(db, provider, thread, [("START", "")], "START", allowed_root=allowed_root)
            resumed_from = "从头开始"
        bm = get_bookmark(db, provider, thread, allowed_root=allowed_root)

    assert bm is not None
    anchor, digest = bm
    if anchor == "START":
        if any(mid == "START" for mid, _ in rows):
            raise CloseoutError("INVALID_OR_DUPLICATE_MESSAGE")
        rows_for_run = [("START", "")] + rows
    else:
        positions = [
            idx
            for idx, (mid, text) in enumerate(rows)
            if mid == anchor and _fp(text) == digest
        ]
        if len(positions) != 1:
            raise CloseoutError("STALE_BOOKMARK")
        if positions[0] == len(rows) - 1:
            return ScreenSummary(0, 0, 0, 1, resumed_from)
        rows_for_run = rows

    outcome = run(
        db,
        "收工",
        provider,
        thread,
        rows_for_run,
        select,
        precheck=precheck,
        batch=batch,
        capture_excluded=capture_excluded,
        allowed_root=allowed_root,
    )
    return ScreenSummary(
        processed=outcome.processed,
        blocked=outcome.blocked,
        added=outcome.added,
        skipped_empty=0,
        resumed_from=resumed_from,
    )


def pending(
    db: str | os.PathLike[str],
    *,
    allowed_root: str | os.PathLike[str] | None = None,
    include_decided: bool = False,
) -> list[dict[str, object]]:
    """Return pending candidates in insertion order (optionally including already-decided items)."""
    with closing(_open(db, create=False, allowed_root=allowed_root)) as cx, cx:
        if include_decided:
            rows = cx.execute(
                "SELECT c.fingerprint, c.provider, c.thread, c.message_id, c.text, c.status, "
                "d.decision, d.note, d.decided_at, d.exported "
                "FROM candidate c LEFT JOIN review_decision d ON c.fingerprint = d.fingerprint "
                "ORDER BY c.rowid"
            ).fetchall()
        else:
            rows = cx.execute(
                "SELECT c.fingerprint, c.provider, c.thread, c.message_id, c.text, c.status "
                "FROM candidate c LEFT JOIN review_decision d ON c.fingerprint = d.fingerprint "
                "WHERE d.fingerprint IS NULL "
                "ORDER BY c.rowid"
            ).fetchall()
        return [dict(x) for x in rows]
