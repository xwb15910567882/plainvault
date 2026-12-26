"""On-demand offline routing, strict index-only selector bridge, and review view builder.


Exclusions enforced:
- No LocalAdapter, local model HTTP services, or PowerShell process probing.
- Callers must explicitly inject an offline selector callable or sender object.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import json
import os
from typing import Callable, Protocol

from .privacy import is_safe_for_screening
from .store import CloseoutError, Outcome, TRIGGERS, _fp, _input, _open, _source, run

DIRECT_LIMIT_MESSAGES = 12
DIRECT_LIMIT_CHARS = 3000

PROVIDER_NAMES = {
    "codex": "Codex",
    "agy": "反重力",
    "dsh": "DSH",
    "export": "显式导出",
}


class OfflineSender(Protocol):
    """Protocol for an injected offline/mock batch classifier returning index JSON."""

    def ready(self) -> None: ...
    def send(self, body: list[dict[str, object]]) -> str: ...


class ReplyError(ValueError):
    """Raised when a batch selector reply fails strict index-only JSON validation."""


def enc(obj: object) -> bytes:
    """Deterministic UTF-8 compact JSON encoding."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def validate_reply(raw: str, ids: set[int], *, normalize_fresh: bool = False) -> dict[str, list[int]]:
    """Validate index-only selector JSON reply {candidate_ids: [...], review_ids: [...]}."""
    def must(ok: bool, code: str) -> None:
        if not ok:
            raise ReplyError(code)

    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        obj = dict(items)
        must(len(obj) == len(items), "DUPLICATE_KEY")
        return obj

    try:
        obj = json.loads(raw, object_pairs_hook=pairs)
    except (json.JSONDecodeError, UnicodeError, TypeError, RecursionError):
        raise ReplyError("INVALID_JSON") from None

    must(type(obj) is dict and set(obj) == {"candidate_ids", "review_ids"}, "INVALID_SHAPE")
    must(all(type(v) is list for v in obj.values()), "INVALID_SHAPE")
    items = obj["candidate_ids"] + obj["review_ids"]
    must(all(type(i) is int for i in items), "INVALID_ID_TYPE")
    must(all(i in ids for i in items), "ID_OUT_OF_BATCH")

    if normalize_fresh:
        # Pending review wins over a conflicting candidate; never promote uncertain items.
        review = list(dict.fromkeys(obj["review_ids"]))
        pending_set = set(review)
        candidates = [i for i in dict.fromkeys(obj["candidate_ids"]) if i not in pending_set]
        return {"candidate_ids": candidates, "review_ids": review}

    must(len(items) == len(set(items)), "REPEATED_ID")
    return {"candidate_ids": list(obj["candidate_ids"]), "review_ids": list(obj["review_ids"])}


class FullscopeSelector:
    """Send only already-filtered original text to an injected offline sender.

    Model/rule output contains indices only; original text is never echoed back from replies.
    """

    def __init__(self, sender: OfflineSender):
        self.sender = sender

    def __call__(self, texts: list[str]) -> list[str | None]:
        if not isinstance(texts, list) or any(not is_safe_for_screening(t) for t in texts):
            # Check the complete authorized batch before any sender.ready() or
            # partial request; a later invalid item must not start a send.
            raise ValueError("PRIVACY_GATE_REQUIRED")
        out: list[str | None] = []
        for pos in range(0, len(texts), 6):
            chunk = texts[pos : pos + 6]
            left = 0
            while left < len(chunk):
                body: list[dict[str, object]] = []
                while left < len(chunk):
                    row = {"id": left + 1, "text": chunk[left], "context": ""}
                    if len(enc(body + [row])) > 12000:
                        if not body:
                            raise ValueError("SAFE_ITEM_TOO_LARGE")
                        break
                    left += 1
                    body.append(row)
                self.sender.ready()
                got = validate_reply(
                    self.sender.send(body),
                    {int(r["id"]) for r in body},
                    normalize_fresh=True,
                )
                for row in body:
                    idx = int(row["id"])
                    out.append(
                        "待核"
                        if idx in got["review_ids"]
                        else "待确认"
                        if idx in got["candidate_ids"]
                        else None
                    )
        return out


def make_view(rows: list[dict[str, object]]) -> dict[str, list[dict[str, object]]]:
    """Group pending candidates into 'candidate' (待确认) and 'review' (待核) with native source."""
    result: dict[str, list[dict[str, object]]] = {"candidate": [], "review": []}
    for x in rows:
        status = x.get("status")
        if status not in ("待核", "待确认"):
            raise ValueError("UNEXPECTED_STATUS")
        provider = str(x["provider"])
        if provider not in PROVIDER_NAMES:
            raise ValueError("UNEXPECTED_PROVIDER")
        group = "review" if status == "待核" else "candidate"
        text = str(x["text"])
        mid = str(x["message_id"])
        thread = str(x["thread"])
        source = f"{PROVIDER_NAMES[provider]} · 会话 {thread} · 消息 {mid}"
        result[group].append(
            {
                "fingerprint": x.get("fingerprint"),
                "raw": text,
                "row": source,
                "source": source,
                "provider": provider,
                "thread": thread,
                "node": mid,
                "start": 0,
                "end": len(text),
                "context": "",
                "status": status,
            }
        )
    return result


@dataclass(frozen=True)
class Window:
    provider: str
    thread: str
    rows: list[tuple[str, str]]
    tail_complete: bool
    native_user_count: int
    visible_context_compacted: bool


@dataclass(frozen=True)
class Routed:
    source: str
    engine: str
    outcome: Outcome


def _verified(win: Window | None, provider: str, thread: str) -> list[tuple[str, str]] | None:
    if (
        not isinstance(win, Window)
        or (win.provider, win.thread) != (provider, thread)
        or win.tail_complete is not True
        or type(win.native_user_count) is not int
    ):
        return None
    rows = list(_input(win.rows))
    return rows if len(rows) == win.native_user_count else None


def _anchor_matches(rows: list[tuple[str, str]], anchor: str, digest: str) -> bool:
    return any(mid == anchor and _fp(text) == digest for mid, text in rows)


def closeout_once(
    db: str | os.PathLike[str],
    *,
    prompt: str,
    provider: str,
    thread: str,
    visible: Window | None,
    read_history: Callable[[str, str, str], Window],
    direct: Callable[[list[str]], list[str | None]] | None,
    offline_short: Callable[[list[str]], list[str | None]] | None = None,
    local: Callable[[list[str]], list[str | None]] | None = None,
    allowed_root: str | os.PathLike[str] | None = None,
) -> Routed:
    """Route verified current or recovered history rows without ever leaking recovered text to direct."""
    if not isinstance(prompt, str) or prompt.strip() not in TRIGGERS:
        raise CloseoutError("EXPLICIT_CLOSEOUT_REQUIRED")
    _source(provider, thread)
    with closing(_open(db, create=False, allowed_root=allowed_root)) as cx:
        row = cx.execute(
            "SELECT anchor, fingerprint FROM bookmark WHERE provider=? AND thread=?",
            (provider, thread),
        ).fetchone()
        if row is None:
            raise CloseoutError("NO_BOOKMARK")
        anchor, digest = row["anchor"], row["fingerprint"]

    rows = _verified(visible, provider, thread)
    source = "current"
    if (
        rows is None
        or visible is None
        or visible.visible_context_compacted is not False
        or not _anchor_matches(rows, anchor, digest)
    ):
        # Exactly one bounded read of the original, registered source.
        window = read_history(provider, thread, anchor)
        rows = _verified(window, provider, thread)
        if rows is None:
            raise CloseoutError("UNVERIFIED_HISTORY")
        if not _anchor_matches(rows, anchor, digest):
            raise CloseoutError("STALE_BOOKMARK")
        source = "history"

    engine = "none"

    def choose(texts: list[str]) -> list[str | None]:
        nonlocal engine
        short = len(texts) <= DIRECT_LIMIT_MESSAGES and sum(map(len, texts)) <= DIRECT_LIMIT_CHARS
        if short and source == "current" and direct is not None:
            engine = "direct"
            return direct(texts)
        if short and source == "history" and offline_short is not None:
            # Must be genuinely local; never reuse live direct context for recovered originals.
            engine = "offline"
            return offline_short(texts)
        if local is None:
            raise CloseoutError("LOCAL_SCREEN_UNAVAILABLE")
        engine = "local"
        return local(texts)

    outcome = run(
        db,
        prompt,
        provider,
        thread,
        rows,
        choose,
        precheck=is_safe_for_screening,
        batch=True,
        allowed_root=allowed_root,
    )
    return Routed(source, engine, outcome)
