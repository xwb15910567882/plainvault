"""Tests for sandbox boundary rejections, static offline guarantees, and end-to-end CLI."""
from __future__ import annotations

import ast
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock
from zipfile import ZIP_DEFLATED, ZipFile

RELEASE_DIR = Path(__file__).resolve().parents[2]
CLOSEOUT_DIR = RELEASE_DIR / "closeout"
if str(RELEASE_DIR) not in sys.path:
    sys.path.insert(0, str(RELEASE_DIR))

from closeout import PACKAGE_FILES, cli, compute_package_hashes  # noqa: E402
from closeout.boundaries import BoundaryError, ensure_safe_db_path, ensure_within_root  # noqa: E402


class BoundaryAndStaticSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir=RELEASE_DIR)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.sample = self.root / "sample.json"
        self.sample.write_text("[]", encoding="utf-8")

    def test_rejects_traversal_outside_root_unc_control_chars_and_forbidden_dirs(self) -> None:
        # Parent traversal
        with self.assertRaisesRegex(BoundaryError, "PATH_TRAVERSAL_REJECTED"):
            ensure_within_root(self.root, self.root / ".." / "AGENTS.md")

        # Absolute path outside allowed_root
        outside = RELEASE_DIR / "README.md"
        with self.assertRaisesRegex(BoundaryError, "OUTSIDE_ALLOWED_ROOT"):
            ensure_within_root(self.root, outside)

        # UNC network path
        with self.assertRaisesRegex(BoundaryError, "UNC_PATH_REJECTED"):
            ensure_within_root(self.root, r"\\fileserver\share\export.json")

        # Control character / NUL injection
        with self.assertRaisesRegex(BoundaryError, "CONTROL_CHAR_IN_PATH"):
            ensure_within_root(self.root, str(self.root / "bad\x00.json"))

        # Forbidden client/profile directory names even if inside sandbox
        for forbidden in (".codex", ".gemini", ".dsh", ".obsidian", "AppData"):
            d = self.root / forbidden
            d.mkdir(exist_ok=True)
            f = d / "sessions.jsonl"
            f.write_text("{}", encoding="utf-8")
            with self.subTest(forbidden=forbidden), self.assertRaisesRegex(
                BoundaryError, "FORBIDDEN_CLIENT_OR_PROFILE_PATH"
            ):
                ensure_within_root(self.root, f)

        # DB outside root or bad extension
        with self.assertRaisesRegex(BoundaryError, "OUTSIDE_ALLOWED_ROOT"):
            ensure_safe_db_path(self.root, self.root.parent / "escape.sqlite")
        with self.assertRaisesRegex(BoundaryError, "INVALID_DB_EXTENSION"):
            ensure_safe_db_path(self.root, self.root / "USER.md")

    def test_rejects_symlink_escape(self) -> None:
        link_path = self.root / "link.json"
        with mock.patch.object(Path, "is_symlink", autospec=True, side_effect=lambda p: p == link_path):
            with mock.patch("os.path.lexists", side_effect=lambda p: Path(p) == link_path or os.path.exists(p)):
                with self.assertRaisesRegex(BoundaryError, "SYMLINK_REJECTED"):
                    ensure_within_root(self.root, link_path)

    def test_static_offline_stdlib_guarantees(self) -> None:
        forbidden_imports = {"subprocess", "http", "urllib", "socket", "tkinter", "ctypes", "requests"}
        forbidden_tokens = ("Path.home", "expanduser", "LOCALAPPDATA", "APPDATA", "USERPROFILE", "127.0.0.1")

        for rel in PACKAGE_FILES:
            if not rel.endswith(".py"):
                continue
            path = CLOSEOUT_DIR / rel
            source = path.read_text(encoding="utf-8")
            for token in forbidden_tokens:
                self.assertNotIn(token, source, f"Forbidden token {token} found in {rel}")
            tree = ast.parse(source, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertNotIn(top, forbidden_imports, f"Forbidden import {top} in {rel}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    self.assertNotIn(top, forbidden_imports, f"Forbidden import {top} in {rel}")

    def test_package_integrity_hashes_match_schemas_and_files(self) -> None:
        hashes = compute_package_hashes()
        self.assertEqual(set(hashes.keys()), set(PACKAGE_FILES))
        self.assertEqual(
            hashes["schemas/candidate.schema.json"],
            "0e850347d10f2d75b41fca22a9656ec10905c82e355907720a64b3ef8465798d",
        )
        self.assertEqual(
            hashes["schemas/event.schema.json"],
            "bf04df42a5b63ed2ced07cd55d783bb0c8b289723456f2b87bcd093fda002058",
        )


class OfflineCliEndToEndTests(unittest.TestCase):
    def _invoke(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_cli_full_offline_pipeline_and_boundary_rejection(self) -> None:
        with tempfile.TemporaryDirectory(dir=RELEASE_DIR) as tmp:
            root = Path(tmp).resolve()
            zip_path = root / "demo_export.zip"
            db_path = root / "closeout.sqlite"
            export_dir = root / "approved_out"

            conv = [
                {
                    "id": "conv-1",
                    "title": "虚构社区活动报名 v0.2",
                    "current_node": "n4",
                    "mapping": {
                        "n1": {
                            "id": "n1",
                            "parent": None,
                            "message": {
                                "id": "n1",
                                "author": {"role": "user"},
                                "content": {"content_type": "text", "parts": ["收工"]},
                                "metadata": {},
                            },
                        },
                        "n2": {
                            "id": "n2",
                            "parent": "n1",
                            "message": {
                                "id": "n2",
                                "author": {"role": "user"},
                                "content": {"content_type": "text", "parts": ["我长期偏好报名草稿只改副本。"]},
                                "metadata": {},
                            },
                        },
                        "n3": {
                            "id": "n3",
                            "parent": "n2",
                            "message": {
                                "id": "n3",
                                "author": {"role": "user"},
                                "content": {"content_type": "text", "parts": ["api_key=TESTONLY_SECRET_123456"]},
                                "metadata": {},
                            },
                        },
                        "n4": {
                            "id": "n4",
                            "parent": "n3",
                            "message": {
                                "id": "n4",
                                "author": {"role": "user"},
                                "content": {"content_type": "text", "parts": ["不确定是否需要补充截止提醒。"]},
                                "metadata": {},
                            },
                        },
                    },
                }
            ]
            with ZipFile(zip_path, "x", ZIP_DEFLATED) as zf:
                zf.writestr("conversations.json", json.dumps(conv, ensure_ascii=False))

            # 1. Inspect export
            code, out, err = self._invoke(["inspect-export", "--root", str(root), "--file", str(zip_path)])
            self.assertEqual(code, 0, err)
            ins = json.loads(out)["result"]
            self.assertEqual(ins["conversations"][0]["id"], "conv-1")
            src_sha = ins["digest"]

            # 2. Screen incrementally (smart-resume starts after n1 "收工")
            code, out, err = self._invoke(
                [
                    "screen",
                    "--root",
                    str(root),
                    "--db",
                    str(db_path),
                    "--provider",
                    "export",
                    "--thread",
                    "conv-1",
                    "--input",
                    str(zip_path),
                    "--conversation",
                    "conv-1",
                    "--keyword",
                    "长期偏好",
                    "--review-keyword",
                    "不确定",
                ]
            )
            self.assertEqual(code, 0, err)
            scr = json.loads(out)["result"]
            self.assertEqual((scr["processed"], scr["blocked"], scr["added"]), (3, 1, 2))
            self.assertFalse(scr["vault_written"])

            # 3. Review list
            code, out, err = self._invoke(["review-list", "--root", str(root), "--db", str(db_path)])
            self.assertEqual(code, 0, err)
            listed = json.loads(out)["result"]
            self.assertEqual((listed["candidate_count"], listed["review_count"]), (1, 1))
            fp = listed["view"]["candidate"][0]["fingerprint"]

            # 4. Decide without --inspect-confirmed fails
            code, _, err = self._invoke(
                [
                    "review-decide",
                    "--root",
                    str(root),
                    "--db",
                    str(db_path),
                    "--fingerprint",
                    fp,
                    "--decision",
                    "approved",
                ]
            )
            self.assertEqual(code, 1)
            self.assertIn("INSPECTION_REQUIRED", err)

            # 5. Decide with --inspect-confirmed succeeds
            code, out, err = self._invoke(
                [
                    "review-decide",
                    "--root",
                    str(root),
                    "--db",
                    str(db_path),
                    "--fingerprint",
                    fp,
                    "--decision",
                    "approved",
                    "--note",
                    "虚构演练确认",
                    "--inspect-confirmed",
                ]
            )
            self.assertEqual(code, 0, err)

            # 6. Export approved batch
            code, out, err = self._invoke(
                [
                    "export-approved",
                    "--root",
                    str(root),
                    "--db",
                    str(db_path),
                    "--export-dir",
                    str(export_dir),
                    "--source-sha256",
                    src_sha,
                ]
            )
            self.assertEqual(code, 0, err)
            exp = json.loads(out)["result"]
            self.assertTrue(exp["markdown_written"])
            self.assertFalse(exp["vault_written"])

            # 7. Reject out-of-root export via CLI
            code, _, err = self._invoke(
                [
                    "inspect-export",
                    "--root",
                    str(root),
                    "--file",
                    str(root / ".." / "AGENTS.md"),
                ]
            )
            self.assertEqual(code, 1)
            self.assertIn("PATH_TRAVERSAL_REJECTED", err)

            # 8. Verify package integrity CLI
            code, out, err = self._invoke(["verify-integrity"])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["result"]["file_count"], len(PACKAGE_FILES))


if __name__ == "__main__":
    unittest.main()
