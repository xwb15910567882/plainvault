"""Tests for on-demand routing, recovered-history isolation, and FullscopeSelector."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

RELEASE_DIR = Path(__file__).resolve().parents[2]
if str(RELEASE_DIR) not in sys.path:
    sys.path.insert(0, str(RELEASE_DIR))

from closeout.privacy import p3_safe  # noqa: E402
from closeout.routing import (  # noqa: E402
    FullscopeSelector,
    ReplyError,
    Window,
    closeout_once,
    make_view,
    validate_reply,
)
from closeout.store import CloseoutError, enroll, pending, run  # noqa: E402


class FakeOfflineSender:
    def __init__(self, reply_text: str) -> None:
        self.reply_text = reply_text
        self.calls: list[list[dict[str, object]]] = []

    def ready(self) -> None:
        return None

    def send(self, body: list[dict[str, object]]) -> str:
        self.calls.append(body)
        return self.reply_text


class RoutingAndSelectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir=RELEASE_DIR)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db = self.root / "routing.sqlite"
        self.first = [("1", "Synthetic test begins")]
        enroll(self.db, "codex", "case", self.first, "1", allowed_root=self.root)
        self.direct_calls: list[list[str]] = []
        self.offline_calls: list[list[str]] = []
        self.local_calls: list[list[str]] = []
        self.history_calls: list[tuple[str, str, str]] = []

    def _direct(self, texts: list[str]) -> list[str | None]:
        self.direct_calls.append(texts)
        return ["待确认" if t.startswith("长期") else None for t in texts]

    def _offline(self, texts: list[str]) -> list[str | None]:
        self.offline_calls.append(texts)
        return ["待确认" if t.startswith("长期") else None for t in texts]

    def _local(self, texts: list[str]) -> list[str | None]:
        self.local_calls.append(texts)
        return ["待确认" if t.startswith("长期") else None for t in texts]

    def _win(self, rows: list[tuple[str, str]], **kw: object) -> Window:
        args: dict[str, object] = {
            "provider": "codex",
            "thread": "case",
            "rows": rows,
            "tail_complete": True,
            "native_user_count": len(rows),
            "visible_context_compacted": False,
        }
        args.update(kw)
        return Window(**args)  # type: ignore[arg-type]

    def _run_case(self, visible: Window | None, history: Window | None, **kw: object):
        def get_history(provider: str, thread: str, anchor: str) -> Window:
            self.history_calls.append((provider, thread, anchor))
            return history  # type: ignore[return-value]

        opts: dict[str, object] = {
            "prompt": "收工",
            "provider": "codex",
            "thread": "case",
            "visible": visible,
            "read_history": get_history,
            "direct": self._direct,
            "offline_short": self._offline,
            "local": self._local,
            "allowed_root": self.root,
        }
        opts.update(kw)
        return closeout_once(self.db, **opts)  # type: ignore[arg-type]

    def test_short_verified_current_uses_direct(self) -> None:
        out = self._run_case(self._win(self.first + [("2", "长期偏好甲"), ("3", "今天下雨")]), None)
        self.assertEqual((out.source, out.engine, out.outcome.added), ("current", "direct", 1))
        self.assertEqual((self.history_calls, self.local_calls), ([], []))

    def test_compacted_refills_from_history_and_never_uses_direct(self) -> None:
        view = self._win([("2", "长期偏好甲")], visible_context_compacted=True)
        hist = self._win(self.first + [("2", "长期偏好甲")])
        out = self._run_case(view, hist)
        self.assertEqual((out.source, out.engine), ("history", "offline"))
        self.assertEqual(self.history_calls, [("codex", "case", "1")])
        self.assertEqual((self.direct_calls, self.local_calls), ([], []))
        self.assertEqual(self.offline_calls, [["长期偏好甲"]])

    def test_recovered_history_never_falls_through_to_direct(self) -> None:
        hist = self._win(self.first + [("2", "长期偏好甲")])
        with self.assertRaisesRegex(CloseoutError, "LOCAL_SCREEN_UNAVAILABLE"):
            self._run_case(None, hist, offline_short=None, local=None)
        self.assertEqual((self.direct_calls, pending(self.db, allowed_root=self.root)), ([], []))
        self.assertEqual(self._run_case(None, hist, offline_short=None).engine, "local")
        self.assertEqual(self.direct_calls, [])

    def test_visible_count_gap_triggers_bounded_history_read(self) -> None:
        rows = self.first + [("3", "长期偏好甲")]
        out = self._run_case(
            self._win(rows, native_user_count=3),
            self._win(self.first + [("2", "今天下雨"), ("3", "长期偏好甲")]),
        )
        self.assertEqual((out.source, out.outcome.processed), ("history", 2))

    def test_long_batch_routes_to_local_after_privacy_gate(self) -> None:
        rows = self.first + [(str(i), f"长期偏好甲{i}") for i in range(2, 16)] + [("16", "api_key=TEST123456789")]
        out = self._run_case(self._win(rows), None)
        self.assertEqual((out.source, out.engine, out.outcome.blocked), ("current", "local", 1))
        self.assertEqual(len(self.local_calls[0]), 14)
        self.assertEqual(self.direct_calls, [])

    def test_stale_anchor_mismatched_thread_and_incomplete_tail_stop(self) -> None:
        with self.assertRaisesRegex(CloseoutError, "STALE_BOOKMARK"):
            self._run_case(None, self._win([("2", "长期偏好甲")]))
        with self.assertRaisesRegex(CloseoutError, "UNVERIFIED_HISTORY"):
            self._run_case(None, self._win(self.first + [("2", "长期偏好甲")], thread="private-other"))
        with self.assertRaisesRegex(CloseoutError, "UNVERIFIED_HISTORY"):
            self._run_case(None, self._win(self.first, tail_complete=False))
        self.assertEqual((pending(self.db, allowed_root=self.root), self.direct_calls, self.local_calls), ([], [], []))

    def test_non_trigger_and_zero_new_messages(self) -> None:
        with self.assertRaisesRegex(CloseoutError, "EXPLICIT_CLOSEOUT_REQUIRED"):
            self._run_case(None, None, prompt="关于收工的一条问题")
        self.assertEqual(self.history_calls, [])
        out = self._run_case(self._win(self.first), None)
        self.assertEqual((out.engine, out.outcome.processed), ("none", 0))

    def test_fullscope_selector_privacy_conflict_resolution_and_make_view(self) -> None:
        sender = FakeOfflineSender('{"candidate_ids":[1,2],"review_ids":[2]}')
        selector = FullscopeSelector(sender)
        self.assertEqual(selector(["甲", "乙", "丙"]), ["待确认", "待核", None])
        self.assertEqual(selector([]), [])
        self.assertEqual(len(sender.calls), 1)

        with self.assertRaisesRegex(ReplyError, "ID_OUT_OF_BATCH"):
            FullscopeSelector(FakeOfflineSender('{"candidate_ids":[8],"review_ids":[]}'))(["甲"])
        with self.assertRaisesRegex(ReplyError, "REPEATED_ID"):
            validate_reply('{"candidate_ids":[1],"review_ids":[1]}', {1}, normalize_fresh=False)
        with self.assertRaisesRegex(ValueError, "PRIVACY_GATE_REQUIRED"):
            selector(["临时测试数据：家庭住址仅作示例"])

        sent = FakeOfflineSender('{"candidate_ids":[1],"review_ids":[2]}')
        r = run(
            self.db,
            "收工",
            "codex",
            "case",
            self.first
            + [
                ("2", "虚构角色长期偏好先看简短提纲。"),
                ("3", "虚构角色曾讨论上班节奏。"),
                ("4", "临时测试数据：家庭住址仅作示例"),
            ],
            FullscopeSelector(sent),
            precheck=p3_safe,
            batch=True,
            allowed_root=self.root,
        )
        self.assertEqual((r.processed, r.added, r.blocked), (3, 2, 1))
        self.assertNotIn("住址", json.dumps(sent.calls, ensure_ascii=False))

        view = make_view(pending(self.db, allowed_root=self.root))
        self.assertEqual(len(view["candidate"]), 1)
        self.assertEqual(len(view["review"]), 1)
        self.assertEqual(view["review"][0]["source"], "Codex · 会话 case · 消息 3")


if __name__ == "__main__":
    unittest.main()
