"""Tests for three-client verbatim readers and explicit JSON/ZIP export import."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from zipfile import ZIP_DEFLATED, ZipFile

RELEASE_DIR = Path(__file__).resolve().parents[2]
if str(RELEASE_DIR) not in sys.path:
    sys.path.insert(0, str(RELEASE_DIR))

from closeout.readers import (  # noqa: E402
    ExportImportError,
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


def _obj(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def _lines(*rows: object) -> bytes:
    return b"\n".join(map(_obj, rows)) + b"\n"


def _agy_row(i: int, txt: str, **opts: object) -> dict[str, object]:
    base: dict[str, object] = {
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "status": "DONE",
        "step_index": i,
        "created_at": "2026-01-01T00:00:00Z",
        "content": f"<USER_REQUEST>\n{txt}\n\n</USER_REQUEST>\n<SYSTEM_METADATA>\nignored\n</SYSTEM_METADATA>",
    }
    base.update(opts)
    return base


def _dsh_row(seq: int, txt: str, kind: str = "user") -> dict[str, object]:
    return {
        "type": "user/message",
        "seq": seq,
        "data": {
            "source": {"kind": kind},
            "content": [{"type": "text", "text": txt}],
        },
    }


def _export_node(
    nid: str,
    parent: str | None,
    role: str,
    text: str,
    *,
    attachments: list[str] | None = None,
) -> dict[str, object]:
    meta = {"attachments": attachments} if attachments else {}
    return {
        "id": nid,
        "parent": parent,
        "message": {
            "id": nid,
            "author": {"role": role},
            "content": {"content_type": "text", "parts": [text]},
            "metadata": meta,
        },
    }


class ThreeClientReadersTests(unittest.TestCase):
    def test_codex_plain_and_parts_in_order(self) -> None:
        raw = _obj(
            {
                "data": [
                    {"id": "m-a", "type": "contextCompaction"},
                    {
                        "id": "m-b",
                        "type": "userMessage",
                        "content": [{"type": "text", "text": "  紫色\n"}, {"type": "text", "text": "更正"}],
                    },
                    {"id": "m-c", "type": "agentMessage", "text": "摘要"},
                ],
                "nextCursor": None,
            }
        )
        self.assertEqual(parse("codex", "fixture", raw), [("m-b", "  紫色\n更正")])

    def test_codex_incomplete_or_duplicate_rejected(self) -> None:
        for data in [
            {"data": [], "nextCursor": "left"},
            {"data": [{"id": "x", "type": "agentMessage"}, {"id": "x", "type": "contextCompaction"}]},
            {"data": [{"id": "u", "type": "userMessage", "content": [{"type": "image"}]}]},
            {"data": [], "nextCursor": ""},
        ]:
            with self.subTest(data=data), self.assertRaises(ValueError):
                parse("codex", "fixture", _obj(data))

    def test_codex_native_page_and_rollout_dedup(self) -> None:
        rpc_page = {
            "data": [
                {"turnId": "turn-1", "item": {"id": "one", "type": "userMessage", "content": [{"type": "text", "text": "原话"}]}},
                {"turnId": "turn-1", "item": {"id": "two", "type": "contextCompaction"}},
                {"turnId": "turn-2", "item": {"id": "three", "type": "userMessage", "content": [{"type": "text", "text": "收工"}]}},
            ],
            "nextCursor": None,
        }
        self.assertEqual(codex_native_page(rpc_page), [("turn-1:one", "原话"), ("turn-2:three", "收工")])
        rpc_page["nextCursor"] = "more"
        with self.assertRaises(ValueError):
            codex_native_page(rpc_page)

        rollout = _lines(
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<system>ignored</system>"}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "长期偏好简短总结"}]}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": "长期偏好简短总结"}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": "收工"}},
        )
        self.assertEqual(
            parse_codex_rollout(rollout),
            [("line:2", "长期偏好简短总结"), ("msg:4", "收工")],
        )

    def test_agy_exact_order_offset_id_and_compact_skip(self) -> None:
        body = "  紫色\n换行  "
        rows = [
            _agy_row(0, body),
            _agy_row(2, "/compact "),
            {"type": "CHECKPOINT", "step_index": 3},
            _agy_row(4, "橙色", created_at="2026-01-01T08:00:00+08:00"),
        ]
        self.assertEqual(
            parse("agy", "fixture", _lines(*rows)),
            [("0:2026-01-01T00:00:00Z", body), ("4:2026-01-01T08:00:00_08:00", "橙色")],
        )

    def test_agy_wrong_order_or_bad_wrapper_rejected(self) -> None:
        for rows in [
            [_agy_row(1, "甲"), _agy_row(1, "乙")],
            [_agy_row(2, "甲"), _agy_row(1, "乙")],
            [_agy_row(1, "甲", content="no wrapper")],
            [_agy_row(1, "甲\n</USER_REQUEST>\n乙")],
            [_agy_row(1, "甲", status="RUNNING")],
        ]:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                parse("agy", "fixture", _lines(*rows))

    def test_dsh_provenance_and_rejections(self) -> None:
        rows = [
            {"type": "session", "id": "fixture"},
            _dsh_row(0, "紫色"),
            _dsh_row(1, "系统检查点", "compact-checkpoint"),
            {"type": "compaction/end", "seq": 2},
            _dsh_row(3, "定时任务", "schedule"),
            _dsh_row(4, "橙色"),
        ]
        self.assertEqual(parse("dsh", "fixture", _lines(*rows)), [("0", "紫色"), ("4", "橙色")])

        head = {"type": "session", "id": "fixture"}
        for thread_id, bad_rows in [
            ("wrong", [head, _dsh_row(0, "甲")]),
            ("fixture", [head, _dsh_row(0, "甲"), _dsh_row(0, "乙")]),
            ("fixture", [head, {"type": "user/message", "seq": 0}]),
            ("fixture", [head, dict(_dsh_row(0, "甲"), seq=True)]),
        ]:
            with self.subTest(thread=thread_id), self.assertRaises(ValueError):
                parse("dsh", thread_id, _lines(*bad_rows))

    def test_duplicate_keys_bad_encoding_and_bounds(self) -> None:
        for provider, raw in [
            ("agy", b'{"type":"CHECKPOINT","type":"USER_INPUT"}'),
            ("agy", b"\xff"),
            ("agy", b"x" * (MAX_BYTES + 1)),
            ("codex", b'{"data":[],"extra":NaN}'),
            ("none", b"{}"),
        ]:
            with self.subTest(provider=provider), self.assertRaises(ValueError):
                parse(provider, "fixture", raw)

    def test_explicit_file_read_rejects_zstd_offline(self) -> None:
        with tempfile.TemporaryDirectory(dir=RELEASE_DIR) as tmp:
            root = Path(tmp)
            zst_file = root / "session.v4.jsonl.zstd"
            zst_file.write_bytes(b"fake-zstd-payload")
            with self.assertRaisesRegex(ValueError, "UNSUPPORTED_ZSTD_OFFLINE"):
                read_client_export_file(root, zst_file, "dsh", "sess-1")


class ExplicitExportImportTests(unittest.TestCase):
    def _sample_conversations(self) -> list[dict[str, object]]:
        return [
            {
                "id": "conv-a",
                "title": "虚构社区活动报名",
                "current_node": "n4",
                "mapping": {
                    "n1": _export_node("n1", None, "user", "我长期偏好周报先列结论。"),
                    "n2": _export_node("n2", "n1", "assistant", "收到，助手回复不应进入用户原话。"),
                    "n3": _export_node("n3", "n2", "user", "附件消息跳过", attachments=["demo.png"]),
                    "n4": _export_node("n4", "n3", "user", "社区活动采用 v0.2 说明。"),
                    "side": _export_node("side", "n1", "user", "旁支内容绝不读取"),
                },
            },
            {
                "id": "conv-b",
                "title": "未选中的对话",
                "current_node": "b1",
                "mapping": {
                    "b1": _export_node("b1", None, "user", "未选会话哨兵文本"),
                },
            },
        ]

    def test_zip_and_json_active_branch_only_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory(dir=RELEASE_DIR) as tmp:
            root = Path(tmp)
            zip_path = root / "synthetic.zip"
            with ZipFile(zip_path, "x", ZIP_DEFLATED) as zf:
                zf.writestr("conversations.json", json.dumps(self._sample_conversations(), ensure_ascii=False))

            src = inspect_export(root, zip_path)
            catalog = list_export_conversations(root, src)
            self.assertEqual([c[0] for c in catalog], ["conv-a", "conv-b"])

            rows = export_user_rows(root, src, "conv-a")
            self.assertEqual(
                rows,
                [("n1", "我长期偏好周报先列结论。"), ("n4", "社区活动采用 v0.2 说明。")],
            )
            joined = "".join(t for _, t in rows)
            self.assertNotIn("旁支内容", joined)
            self.assertNotIn("未选会话哨兵文本", joined)
            self.assertNotIn("附件消息跳过", joined)

            span = reopen_export_span(root, src, ["conv-a"], "conv-a", "n1", 0, 5)
            self.assertEqual(span, "我长期偏好")

            # Tampering with the ZIP after inspect_export must fail with SOURCE_CHANGED.
            with zip_path.open("ab") as fh:
                fh.write(b"tamper")
            with self.assertRaisesRegex(ExportImportError, "SOURCE_CHANGED"):
                read_selected_export(root, src, ["conv-a"])

    def test_cyclic_branch_and_unsafe_zip_member_rejected(self) -> None:
        with tempfile.TemporaryDirectory(dir=RELEASE_DIR) as tmp:
            root = Path(tmp)
            cyclic_json = root / "cyclic.json"
            cyclic_json.write_text(
                json.dumps(
                    [
                        {
                            "id": "bad",
                            "current_node": "a",
                            "mapping": {
                                "a": _export_node("a", "b", "user", "循环A"),
                                "b": _export_node("b", "a", "user", "循环B"),
                            },
                        }
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            src = inspect_export(root, cyclic_json)
            with self.assertRaisesRegex(ExportImportError, "BROKEN_OR_CYCLIC_BRANCH"):
                read_selected_export(root, src, ["bad"])

            bad_zip = root / "unsafe.zip"
            with ZipFile(bad_zip, "x", ZIP_DEFLATED) as zf:
                zf.writestr("../escape.txt", "nope")
                zf.writestr("conversations.json", "[]")
            with self.assertRaisesRegex(ExportImportError, "UNSAFE_ZIP_MEMBER"):
                inspect_export(root, bad_zip)


if __name__ == "__main__":
    unittest.main()
