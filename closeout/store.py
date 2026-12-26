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
import os
from pathlib import Path
import re
import sqlite3
from typing import Callable

from .boundaries import ensure_safe_db_path
from .privacy import MAX_SAFE_TEXT_LEN, SENSITIVE, p3_safe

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
        if capture_excluded:
            # Do not use executescript here: it implicitly commits the bookmark transaction.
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
            if len(text) > MAX_SAFE_TEXT_LEN or SENSITIVE.search(text) or not precheck(text):
                blocked += 1
                excluded(mid, text, "length" if len(text) > MAX_SAFE_TEXT_LEN else "privacy")
                continue
            items.append((mid, text))
        decisions = select([t for _, t in items]) if batch and items else [select(t) for _, t in items]
        if not isinstance(decisions, list) or len(decisions) != len(items):
            raise CloseoutError("INVALID_REVIEW_BATCH")
        for (mid, text), decision in zip(items, decisions):
            if decision is None:
                excluded(mid, text, "selector")
                continue
            if decision not in ("待确认", "待核"):
                raise CloseoutError("UNSUPPORTED_REVIEW_DECISION")
            wrote = cx.execute(
                "INSERT OR IGNORE INTO candidate VALUES (?,?,?,?,?,?)",
                (_fp(text), provider, thread, mid, text, decision),
            )
            added += wrote.rowcount
        if new:
            mid, text = new[-1]
            cx.execute(
                "INSERT INTO receipt VALUES (?,?,?,?,?,?)",
                (provider, thread, mid, len(new), blocked, added),
            )
            cx.execute(
                "UPDATE bookmark SET anchor=?, fingerprint=? WHERE provider=? AND thread=?",
                (mid, _fp(text), provider, thread),
            )
        return Outcome(len(new), blocked, added)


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
    precheck: Callable[[str], bool] = p3_safe,
    batch: bool = True,
    capture_excluded: bool = False,
    allowed_root: str | os.PathLike[str] | None = None,
) -> ScreenSummary:
    """Screen one explicitly selected session incrementally using smart-resume and privacy gates."""
    _source(provider, thread)
    rows = _input(rows)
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
