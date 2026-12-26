"""Regression coverage for explicit desktop bookmarks, recovery and cross-source provenance."""
from __future__ import annotations

from contextlib import closing
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from closeout import store


class DesktopBookmarksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "review.sqlite"
        self.rows = [("m1", "长期偏好蓝色"), ("m2", "收工")]
        self.seen = []

    def select(self, texts):
        self.seen.extend(texts)
        return ["待确认"] * len(texts)

    def run_desktop(self, rows=None, *, provider="codex", thread="test", select=None, **kwargs):
        return store.process_incremental(
            self.db, provider, thread, self.rows if rows is None else rows,
            select or self.select, desktop_mode=True, capture_excluded=True,
            allowed_root=self.root, **kwargs,
        )

    def bookmark(self):
        return store.get_bookmark(self.db, "codex", "test", allowed_root=self.root)

    def token(self, rows):
        return store.desktop_recovery_token(
            self.db, "codex", "test", rows, allowed_root=self.root,
        )

    def test_first_requires_choice_and_never_silently_uses_current_trigger(self):
        with self.assertRaisesRegex(store.CloseoutError, "INITIAL_ANCHOR_REQUIRED"):
            self.run_desktop()
        self.assertIsNone(self.bookmark())
        self.assertEqual(self.seen, [])
        with self.assertRaisesRegex(store.CloseoutError, "INVALID_INITIAL_ANCHOR"):
            self.run_desktop(initial_anchor="m2")
        self.assertIsNone(self.bookmark())
        result = self.run_desktop(initial_anchor="START")
        self.assertEqual((result.processed, result.added), (2, 1))
        self.assertEqual(self.seen, ["长期偏好蓝色"])
        self.assertEqual(self.bookmark()[0], "m2")

    def test_historical_anchor_exact_nonterminal(self):
        rows = self.rows + [("m3", "长期偏好红色"), ("m4", "结束工作")]
        with self.assertRaisesRegex(store.CloseoutError, "INVALID_INITIAL_ANCHOR"):
            self.run_desktop(rows, initial_anchor="m1")
        result = self.run_desktop(rows, initial_anchor="m2")
        self.assertEqual((result.processed, result.added), (2, 1))
        self.assertEqual(self.seen, ["长期偏好红色"])
        self.assertEqual(self.bookmark()[0], "m4")
        with self.assertRaisesRegex(store.CloseoutError, "INITIAL_ANCHOR_NOT_APPLICABLE"):
            self.run_desktop(rows, initial_anchor="START")

    def test_unchanged_prefix_only_screens_append(self):
        self.run_desktop(initial_anchor="START")
        self.seen.clear()
        rows = self.rows + [("m3", "长期偏好白色")]
        result = self.run_desktop(rows)
        self.assertEqual((result.processed, result.added), (1, 1))
        self.assertEqual(self.seen, ["长期偏好白色"])
        self.seen.clear()
        self.assertEqual(self.run_desktop(rows).processed, 0)
        self.assertEqual(self.seen, [])

    def test_prefix_insertion_rewrite_reorder_deletion_and_empty_fail_without_progress(self):
        self.run_desktop(initial_anchor="START")
        before = self.bookmark()
        self.seen.clear()
        for changed in (
            [("m1", self.rows[0][1]), ("other", "长期偏好白色"), self.rows[1]],
            [("m1", "长期偏好红色"), self.rows[1]],
            [self.rows[1], self.rows[0]],
            [self.rows[1]],
            [],
        ):
            with self.subTest(changed=changed):
                with self.assertRaisesRegex(store.CloseoutError, "STALE_BOOKMARK"):
                    self.run_desktop(changed)
                self.assertEqual(self.bookmark(), before)
        self.assertEqual(self.seen, [])

    def test_old_default_bookmark_stops_until_explicit_recovery(self):
        store.process_incremental(
            self.db, "codex", "test", self.rows, self.select,
            smart_resume=True, allowed_root=self.root,
        )
        self.assertEqual(self.bookmark()[0], "m2")
        self.assertEqual(self.seen, [])
        with self.assertRaisesRegex(store.CloseoutError, "UNPROVEN_BOOKMARK"):
            self.run_desktop()
        token = self.token(self.rows)
        result = self.run_desktop(recovery_token=token)
        self.assertEqual((result.processed, result.added), (2, 1))
        self.assertEqual(self.seen, ["长期偏好蓝色"])
        with self.assertRaisesRegex(store.CloseoutError, "RECOVERY_NOT_NEEDED"):
            self.run_desktop(recovery_token=token)

    def test_recovery_is_bound_to_snapshot_and_preserves_decisions(self):
        self.run_desktop(initial_anchor="START")
        old = store.pending(self.db, allowed_root=self.root)[0]
        with closing(sqlite3.connect(self.db)) as cx, cx:
            cx.execute(
                "INSERT INTO review_decision VALUES (?,?,?,?,?)",
                (old["fingerprint"], "approved", "synthetic", "2026-12-26T00:00:00Z", 1),
            )
        changed = [self.rows[0], ("insert", "长期偏好白色"), self.rows[1]]
        token = self.token(changed)
        self.seen.clear()
        with self.assertRaisesRegex(store.CloseoutError, "INVALID_RECOVERY_TOKEN"):
            self.run_desktop(changed + [("m3", "长期偏好红色")], recovery_token=token)
        self.assertEqual(self.seen, [])
        result = self.run_desktop(changed, recovery_token=token)
        self.assertEqual((result.processed, result.added), (3, 1))
        with closing(sqlite3.connect(self.db)) as cx, cx:
            self.assertEqual(cx.execute("SELECT decision, exported FROM review_decision").fetchall(),
                             [("approved", 1)])
            self.assertEqual(cx.execute("SELECT COUNT(*) FROM receipt").fetchone()[0], 1)
        self.assertEqual(len(store.pending(self.db, allowed_root=self.root)), 1)
        self.assertEqual(self.run_desktop(changed).processed, 0)

    def test_failed_initial_or_recovery_classifier_is_atomic(self):
        def fail(_):
            raise RuntimeError("synthetic failure")
        with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
            self.run_desktop(initial_anchor="START", select=fail)
        self.assertIsNone(self.bookmark())
        self.run_desktop(initial_anchor="START")
        before = self.bookmark()
        changed = [("m1", "长期偏好红色"), self.rows[1]]
        token = self.token(changed)
        with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
            self.run_desktop(changed, recovery_token=token, select=fail)
        self.assertEqual(self.bookmark(), before)
        self.assertEqual(self.token(changed), token)
        self.assertEqual(self.run_desktop(changed, recovery_token=token).added, 1)

    def test_cross_source_duplicate_observed_even_if_selector_skips_preserving_rejection(self):
        self.run_desktop(initial_anchor="START")
        old = store.pending(self.db, allowed_root=self.root)[0]
        with closing(sqlite3.connect(self.db)) as cx, cx:
            cx.execute(
                "INSERT INTO review_decision VALUES (?,?,?,?,?)",
                (old["fingerprint"], "rejected", "synthetic", "2026-12-26T00:00:00Z", 0),
            )
        result = self.run_desktop(
            [("other", self.rows[0][1])], provider="dsh", thread="other",
            initial_anchor="START", select=lambda texts: [None] * len(texts),
        )
        self.assertEqual(result.added, 0)
        observations = store.desktop_observations(self.db, allowed_root=self.root)
        self.assertEqual([(r["provider"], r["thread"], r["message_id"], r["state"])
                          for r in observations],
                         [("codex", "test", "m1", "observed"),
                          ("dsh", "other", "other", "revisit_required")])
        self.assertTrue(all(r["fingerprint"] == old["fingerprint"] and "text" not in r
                            for r in observations))
        self.assertEqual(store.pending(self.db, allowed_root=self.root), [])
        with closing(sqlite3.connect(self.db)) as cx, cx:
            self.assertEqual(cx.execute("SELECT decision FROM review_decision").fetchall(), [("rejected",)])
        self.run_desktop([("other", self.rows[0][1])], provider="dsh", thread="other")
        self.assertEqual(store.desktop_observations(self.db, allowed_root=self.root), observations)

    def test_observation_limit_is_strict_and_latest_first(self):
        self.run_desktop(initial_anchor="START")
        self.run_desktop(
            [("other", self.rows[0][1])], provider="dsh", thread="other",
            initial_anchor="START",
        )
        all_rows = store.desktop_observations(self.db, allowed_root=self.root)
        self.assertEqual(len(all_rows), 2)
        self.assertEqual(
            store.desktop_observations(self.db, allowed_root=self.root, limit=1),
            [all_rows[-1]],
        )
        self.assertEqual(
            store.desktop_observations(self.db, allowed_root=self.root, limit=1000),
            list(reversed(all_rows)),
        )
        for invalid in (True, False, 0, -1, 1001, 1.0, "1"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(
                store.CloseoutError, "INVALID_OBSERVATION_LIMIT"
            ):
                store.desktop_observations(self.db, allowed_root=self.root, limit=invalid)

    def test_sensitive_gate_not_weakened_in_recovery(self):
        self.run_desktop(initial_anchor="START")
        changed = [("m1", "密码：SYNTHETIC-NOT-A-REAL-CREDENTIAL"), self.rows[1]]
        token = self.token(changed)
        self.seen.clear()
        result = self.run_desktop(changed, recovery_token=token, precheck=lambda _: True)
        self.assertEqual((result.processed, result.blocked, result.added), (2, 1, 0))
        self.assertEqual(self.seen, [])
        self.assertNotIn(b"SYNTHETIC-NOT-A-REAL-CREDENTIAL", self.db.read_bytes())

if __name__ == "__main__":
    unittest.main()
