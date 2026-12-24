"""Tests for SQLite bookmarks, incremental smart-resume, dedup, privacy gate, and rollback."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

RELEASE_DIR = Path(__file__).resolve().parents[2]
if str(RELEASE_DIR) not in sys.path:
    sys.path.insert(0, str(RELEASE_DIR))

from closeout.privacy import exclude_one_batch_option, p3_safe, preview_snippet  # noqa: E402
from closeout.store import (  # noqa: E402
    CloseoutError,
    enroll,
    get_bookmark,
    pending,
    process_incremental,
    run,
)


class StoreAndBookmarkTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir=RELEASE_DIR)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db = self.root / "review.sqlite"
        self.first = [("1", "Synthetic test begins")]
        enroll(self.db, "codex", "case", self.first, "1", allowed_root=self.root)

    def _select(self, text: str) -> str | None:
        return "待确认" if "长期偏好" in text else None

    def _go(self, more: list[tuple[str, str]], fn=None, cmd: str = "收工"):
        return run(
            self.db,
            cmd,
            "codex",
            "case",
            self.first + more,
            fn or self._select,
            precheck=p3_safe,
            allowed_root=self.root,
        )

    def test_increment_only_and_idempotency(self) -> None:
        r = self._go([("2", "更正：长期偏好蓝色"), ("3", "今天下雪")])
        self.assertEqual((r.added, r.processed), (1, 2))
        self.assertEqual(pending(self.db, allowed_root=self.root)[0]["text"], "更正：长期偏好蓝色")
        r2 = self._go([("2", "更正：长期偏好蓝色"), ("3", "今天下雪")])
        self.assertEqual((r2.processed, r2.added), (0, 0))

    def test_no_action_unless_exact_trigger(self) -> None:
        with self.assertRaisesRegex(CloseoutError, "EXPLICIT_CLOSEOUT_REQUIRED"):
            self._go([("2", "长期偏好蓝色")], cmd="现在说收工是什么意思")
        self.assertEqual(self._go([("2", "长期偏好蓝色")]).processed, 1)

    def test_stale_or_tampered_bookmark_never_scans_old_history(self) -> None:
        with self.assertRaisesRegex(CloseoutError, "STALE_BOOKMARK"):
            run(self.db, "收工", "codex", "case", [("2", "长期偏好白色")], self._select, allowed_root=self.root)
        with self.assertRaisesRegex(CloseoutError, "STALE_BOOKMARK"):
            run(
                self.db,
                "收工",
                "codex",
                "case",
                [("1", "已篡改锚点原话"), ("2", "长期偏好白色")],
                self._select,
                allowed_root=self.root,
            )
        self.assertEqual(pending(self.db, allowed_root=self.root), [])

    def test_classifier_failure_rolls_back_all(self) -> None:
        def fail_on_3(text: str) -> str | None:
            if text == "3":
                raise RuntimeError("fixture failure")
            return "待确认"

        with self.assertRaises(RuntimeError):
            self._go([("2", "长期偏好红色"), ("3", "3")], fail_on_3)
        self.assertEqual(pending(self.db, allowed_root=self.root), [])
        self.assertEqual(self._go([("2", "长期偏好红色"), ("3", "3")]).processed, 2)

    def test_sensitive_text_never_reaches_classifier_or_db(self) -> None:
        seen: list[str] = []
        r = self._go(
            [
                ("2", "api_key=TESTONLY123456789"),
                ("3", "临时测试数据：家庭住址仅作示例"),
                ("4", "长期偏好绿色"),
            ],
            lambda text: seen.append(text) or "待确认",
        )
        self.assertEqual(seen, ["长期偏好绿色"])
        self.assertEqual((r.blocked, r.added), (2, 1))
        raw_db = self.db.read_bytes().decode("utf-8", errors="ignore")
        self.assertNotIn("TESTONLY123456789", raw_db)
        self.assertNotIn("家庭住址", raw_db)

    def test_duplicate_across_threads_and_duplicate_input_ids(self) -> None:
        self._go([("2", "长期偏好绿色")])
        enroll(self.db, "dsh", "case", self.first, "1", allowed_root=self.root)
        r = run(
            self.db,
            "收工",
            "dsh",
            "case",
            self.first + [("10", "长期偏好绿色")],
            self._select,
            allowed_root=self.root,
        )
        self.assertEqual((r.processed, r.added), (1, 0))
        self.assertEqual(len(pending(self.db, allowed_root=self.root)), 1)

        with self.assertRaisesRegex(CloseoutError, "INVALID_OR_DUPLICATE_MESSAGE"):
            self._go([("1", "重复ID")])

    def test_reenroll_fails_without_resetting(self) -> None:
        with self.assertRaisesRegex(CloseoutError, "ALREADY_ENROLLED"):
            enroll(self.db, "codex", "case", self.first, "1", allowed_root=self.root)
        self.assertEqual(self._go([("2", "长期偏好红色")]).processed, 1)

    def test_smart_resume_and_stale_bookmark_in_incremental_mode(self) -> None:
        db2 = self.root / "inc.sqlite"
        rows = [
            ("m1", "前天的旧长期偏好"),
            ("m2", "收工"),
            ("m3", "今天新加的长期偏好"),
        ]
        seen: list[str] = []

        def fake_batch(texts: list[str]) -> list[str | None]:
            seen.extend(texts)
            return ["待确认" if "长期偏好" in t else None for t in texts]

        s1 = process_incremental(db2, "agy", "thread-1", rows, fake_batch, smart_resume=True, allowed_root=self.root)
        self.assertEqual(seen, ["今天新加的长期偏好"])
        self.assertEqual((s1.processed, s1.added, s1.skipped_empty), (1, 1, 0))
        self.assertIn("第 2 条", s1.resumed_from or "")
        self.assertEqual(get_bookmark(db2, "agy", "thread-1", allowed_root=self.root)[0], "m3")

        # Re-run at tail is idempotent and does not call selector.
        seen.clear()
        s2 = process_incremental(db2, "agy", "thread-1", rows, fake_batch, smart_resume=True, allowed_root=self.root)
        self.assertEqual(seen, [])
        self.assertEqual((s2.processed, s2.added, s2.skipped_empty), (0, 0, 1))

        # Stale bookmark when m3 disappears or changes must fail hard.
        with self.assertRaisesRegex(CloseoutError, "STALE_BOOKMARK"):
            process_incremental(
                db2,
                "agy",
                "thread-1",
                [("m1", "前天的旧长期偏好"), ("m4", "新消息")],
                fake_batch,
                smart_resume=True,
                allowed_root=self.root,
            )

    def test_preview_mask_and_one_batch_prefilter(self) -> None:
        self.assertEqual(preview_snippet("我的 api_key=sk-TEST_ONLY_NOT_A_REAL_SECRET_0000"), "含敏感词预览已隐藏")
        self.assertEqual(preview_snippet("虚构项目周报整理"), "虚构项目周报整理")

        card = {
            "provider_verified": True,
            "conversation_id": "c1",
            "message_id": "m1",
            "options": ["仅本批跳过", "长期保留"],
            "scope_by_option": ["one_batch", "persistent"],
        }
        sel_skip = {
            "provider_verified": True,
            "role": "user",
            "event_kind": "option_selection",
            "conversation_id": "c1",
            "reply_to_id": "m1",
            "selected": 0,
            "text": "仅本批跳过",
        }
        sel_keep = dict(sel_skip, selected=1, text="长期保留")
        self.assertEqual(exclude_one_batch_option(sel_skip, card), (True, "verified_one_batch_option"))
        self.assertEqual(exclude_one_batch_option(sel_keep, card), (False, "keep_for_review"))
        self.assertEqual(
            exclude_one_batch_option(dict(sel_skip, provider_verified=False), card),
            (False, "keep_for_review"),
        )


if __name__ == "__main__":
    unittest.main()
