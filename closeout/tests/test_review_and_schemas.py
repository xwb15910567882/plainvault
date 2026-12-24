"""Tests for JSON schema validators, human review flow, and non-overwriting export."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

RELEASE_DIR = Path(__file__).resolve().parents[2]
if str(RELEASE_DIR) not in sys.path:
    sys.path.insert(0, str(RELEASE_DIR))

from closeout.privacy import p3_safe  # noqa: E402
from closeout.review import (  # noqa: E402
    HumanReviewSession,
    ReviewError,
    SchemaValidationError,
    build_event_records,
    validate_candidate_record,
    validate_event_record,
)
from closeout.store import enroll, run  # noqa: E402


class ReviewAndSchemasTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir=RELEASE_DIR)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db = self.root / "review.sqlite"
        enroll(self.db, "agy", "demo-thread", [("0", "开场")], "0", allowed_root=self.root)
        run(
            self.db,
            "收工",
            "agy",
            "demo-thread",
            [
                ("0", "开场"),
                ("1", "我长期偏好周报先写三点结论，含反引号 ``` 示例。"),
                ("2", "不确定社区活动是否固定在周六。"),
            ],
            lambda texts: ["待确认", "待核"],
            precheck=p3_safe,
            batch=True,
            allowed_root=self.root,
        )

    def test_event_schema_validation_and_duplicate_tracking(self) -> None:
        src_hash = hashlib.sha256(b"fixture").hexdigest().upper()
        events = build_event_records(
            "dsh",
            "sess-demo",
            [("1", "长期偏好简洁排版"), ("2", "长期偏好简洁排版")],
            import_batch_id="batch-20261223",
            source_file="synthetic.jsonl",
            source_hash=src_hash,
        )
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["processing"]["status"], "parsed")
        self.assertEqual(events[1]["processing"]["status"], "duplicate")
        self.assertEqual(events[1]["processing"]["duplicate_of"], events[0]["capture_id"])

        # Negative cases: duplicate without duplicate_of, parse_failed without error, extra key
        bad_dup = json.loads(json.dumps(events[1]))
        bad_dup["processing"]["duplicate_of"] = None
        with self.assertRaisesRegex(SchemaValidationError, "EVENT_DUPLICATE_REQUIRES_TARGET"):
            validate_event_record(bad_dup)

        bad_fail = json.loads(json.dumps(events[0]))
        bad_fail["processing"]["status"] = "parse_failed"
        with self.assertRaisesRegex(SchemaValidationError, "EVENT_PARSE_FAILED_REQUIRES_ERROR"):
            validate_event_record(bad_fail)

        bad_extra = json.loads(json.dumps(events[0]))
        bad_extra["extra"] = 1
        with self.assertRaisesRegex(SchemaValidationError, "EVENT_INVALID_KEYS"):
            validate_event_record(bad_extra)

    def test_candidate_schema_negative_cases(self) -> None:
        good = {
            "id": "cand-abc123",
            "created_at": "2026-12-23T12:00:00Z",
            "type": "preference",
            "content": "长期偏好简短总结",
            "source": {"path": "offline://agy/demo#1", "quote": "长期偏好简短总结", "sha256": None, "capture_id": None},
            "assertion": "user_explicit",
            "verification": "confirmed",
            "sensitivity": "internal",
            "status": "approved",
        }
        validate_candidate_record(good)

        with self.assertRaisesRegex(SchemaValidationError, "CANDIDATE_INVALID_ID"):
            validate_candidate_record(dict(good, id="bad-id"))
        with self.assertRaisesRegex(SchemaValidationError, "CANDIDATE_ADDITIONAL_PROPERTY"):
            validate_candidate_record(dict(good, unknown="x"))
        with self.assertRaisesRegex(SchemaValidationError, "CANDIDATE_INVALID_REVIEW_DUE"):
            validate_candidate_record(dict(good, review_due="2026-02-30"))

    def test_human_review_requires_inspection_and_exports_without_overwrite(self) -> None:
        session = HumanReviewSession(self.root, self.db)
        items = session.list_pending()
        self.assertEqual(len(items), 2)
        fp_approve = str(items[0]["fingerprint"])
        fp_reject = str(items[1]["fingerprint"])

        # Cannot decide before explicit inspection
        with self.assertRaisesRegex(ReviewError, "INSPECTION_REQUIRED"):
            session.decide(fp_approve, "approved")

        # Inspect both, approve first, reject second
        inspected = session.inspect(fp_approve)
        self.assertIn("三点结论", str(inspected["text"]))
        session.decide(fp_approve, "approved", note="虚构样例人工核准")
        session.inspect(fp_reject)
        session.decide(fp_reject, "rejected", note="临时疑问不入档")

        self.assertEqual(session.list_pending(), [])

        src_fp = hashlib.sha256(b"synthetic-source").hexdigest()
        export_dir = self.root / "reviewed_out"
        first_export = session.export_approved_batch(export_dir, source_fingerprint=src_fp)
        self.assertTrue(first_export["markdown_written"])
        self.assertTrue(first_export["json_written"])
        self.assertFalse(first_export["vault_written"])

        md_path = Path(str(first_export["markdown_path"]))
        json_path = Path(str(first_export["json_path"]))
        md_text = md_path.read_text(encoding="utf-8")
        self.assertIn("````", md_text)  # Dynamic fence longer than embedded ```
        self.assertIn("未自动写入个人档案（USER.md）或正式知识库", md_text)
        self.assertNotIn("不确定社区活动", md_text)

        exported_json = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(len(exported_json["candidates"]), 1)
        validate_candidate_record(exported_json["candidates"][0])

        # Identical re-export returns written=False without creating duplicates
        second_export = session.export_approved_batch(export_dir, source_fingerprint=src_fp)
        self.assertFalse(second_export["markdown_written"])
        self.assertFalse(second_export["json_written"])

        # Conflicting pre-existing file must raise EXPORT_CONFLICT and preserve original
        md_path.write_text("existing-protected-content", encoding="utf-8")
        with self.assertRaisesRegex(ReviewError, "EXPORT_CONFLICT"):
            session.export_approved_batch(export_dir, source_fingerprint=src_fp)
        self.assertEqual(md_path.read_text(encoding="utf-8"), "existing-protected-content")


if __name__ == "__main__":
    unittest.main()
