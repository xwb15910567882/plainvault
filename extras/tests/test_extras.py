"""Unit, security, loopback mock, UI state machine, and core isolation tests for `extras/`."""

from __future__ import annotations

import ast
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from closeout import cli as closeout_cli  # noqa: E402
from closeout.privacy import is_safe_for_screening  # noqa: E402
from closeout.review import ReviewError  # noqa: E402
from closeout.routing import ReplyError  # noqa: E402
from closeout.store import pending  # noqa: E402
from extras import local_llm, review_ui, syncthing_adapter  # noqa: E402
from extras._loopback import LoopbackError, parse_loopback_endpoint  # noqa: E402


def _make_work_root() -> Path:
    base = Path(os.environ.get("EXTRAS_TEST_WORKDIR", str(REPO_ROOT / ".extras-test-work")))
    base.mkdir(parents=True, exist_ok=True)
    case_dir = base / ("case-" + uuid.uuid4().hex[:12])
    case_dir.mkdir()
    return case_dir


def _cleanup_work_root(case_dir: Path) -> None:
    shutil.rmtree(case_dir, ignore_errors=True)
    parent = case_dir.parent
    try:
        if parent.exists() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass


def _build_demo_zip(zip_path: Path, texts: list[str]) -> None:
    mapping: dict[str, object] = {}
    prev: str | None = None
    for idx, text in enumerate(texts, start=1):
        nid = f"n{idx}"
        mapping[nid] = {
            "id": nid,
            "parent": prev,
            "message": {
                "id": nid,
                "author": {"role": "user"},
                "content": {"content_type": "text", "parts": [text]},
                "metadata": {},
            },
        }
        prev = nid
    conv = [
        {
            "id": "conv-1",
            "title": "虚构 P2 演练",
            "current_node": prev,
            "mapping": mapping,
        }
    ]
    with ZipFile(zip_path, "x", ZIP_DEFLATED) as zf:
        zf.writestr("conversations.json", json.dumps(conv, ensure_ascii=False))


class _MockServer:
    def __init__(self, handler_factory) -> None:
        self.requests: list[dict[str, object]] = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_factory(self.requests))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "_MockServer":
        self.thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def _llm_handler(reply_fn, *, redirect_path: str | None = None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, obj: object) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            self.requests_log.append({"method": "GET", "path": self.path, "body": ""})
            if redirect_path == self.path:
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:1/never-follow")
                self.end_headers()
                return
            if self.path == "/v1/models":
                self._send_json(200, {"object": "list", "data": [{"id": "demo-model"}]})
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            self.requests_log.append({"method": "POST", "path": self.path, "body": raw})
            if redirect_path == self.path:
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:1/never-follow")
                self.end_headers()
                return
            if self.path == "/v1/chat/completions":
                content = reply_fn(json.loads(raw))
                self._send_json(200, {"choices": [{"message": {"role": "assistant", "content": content}}]})
                return
            self._send_json(404, {"error": "not_found"})

    def factory(requests_log: list[dict[str, object]]):
        return type("BoundLLMHandler", (Handler,), {"requests_log": requests_log})

    return factory


class LocalLLMTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = _make_work_root()
        self.addCleanup(_cleanup_work_root, self.work)

    def test_rejects_non_loopback_dns_proxy_and_creds_urls(self) -> None:
        bad_urls = (
            "https://example.invalid/v1",
            "http://192.0.2.1:8080/v1",
            "http://localhost:8080/v1",
            "http://user:pass@127.0.0.1:8080/v1",
            "http://127.0.0.1:8080/v1?redirect=http://example.invalid",
            "http://127.0.0.1/v1",
            "file:///etc/hosts",
            "http://127.0.0.1:8080/unexpected",
        )
        for bad in bad_urls:
            with self.subTest(bad=bad), self.assertRaises(LoopbackError):
                local_llm.LoopbackOpenAISender(bad, "demo-model")
        # Valid IPv6 loopback accepted
        host, port, _ = parse_loopback_endpoint("http://[::1]:8080/v1", allowed_paths=("/v1",))
        self.assertEqual((host, port), ("::1", 8080))

    def test_redirect_stops_without_second_request(self) -> None:
        with _MockServer(_llm_handler(lambda _: '{"candidate_ids":[],"review_ids":[]}', redirect_path="/v1/models")) as srv:
            sender = local_llm.LoopbackOpenAISender(srv.url, "demo-model")
            with self.assertRaisesRegex(LoopbackError, "REDIRECT_FORBIDDEN"):
                sender.ready()
            self.assertEqual(len(srv.requests), 1)

        with _MockServer(
            _llm_handler(lambda _: '{"candidate_ids":[],"review_ids":[]}', redirect_path="/v1/chat/completions")
        ) as srv:
            sender = local_llm.LoopbackOpenAISender(srv.url, "demo-model")
            sender.ready()
            with self.assertRaisesRegex(LoopbackError, "REDIRECT_FORBIDDEN"):
                sender.send([{"id": 1, "text": "虚构偏好", "context": ""}])
            self.assertEqual([r["path"] for r in srv.requests], ["/v1/models", "/v1/chat/completions"])

    def test_oversized_export_rejected_before_any_http_request(self) -> None:
        zip_path = self.work / "too_big.zip"
        db_path = self.work / "review.sqlite"
        # Build a real uncompressed valid ZIP > 2 MiB (default EXPORT_MAX_BYTES).
        conv = [
            {
                "id": "conv-1",
                "title": "虚构超限演练",
                "current_node": "n1",
                "mapping": {
                    "n1": {
                        "id": "n1",
                        "parent": None,
                        "message": {
                            "id": "n1",
                            "author": {"role": "user"},
                            "content": {"content_type": "text", "parts": ["a" * (2 * 1024 * 1024 + 4096)]},
                            "metadata": {},
                        },
                    }
                },
            }
        ]
        with ZipFile(zip_path, "x", ZIP_STORED) as zf:
            zf.writestr("conversations.json", json.dumps(conv, ensure_ascii=False))
        self.assertGreater(zip_path.stat().st_size, 2 * 1024 * 1024)

        with _MockServer(_llm_handler(lambda _: '{"candidate_ids":[1],"review_ids":[]}')) as srv:
            err = io.StringIO()
            with redirect_stderr(err):
                code = local_llm.main(
                    [
                        "screen",
                        "--root",
                        str(self.work),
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
                        "--endpoint",
                        srv.url,
                        "--model",
                        "demo-model",
                    ]
                )
            self.assertEqual(code, 1)
            self.assertIn("SIZE_LIMIT", err.getvalue())
            self.assertEqual(len(srv.requests), 0)

    def test_direct_send_rejects_sensitive_context_extra_fields_nonstr_and_dup_ids(self) -> None:
        sender = local_llm.LoopbackOpenAISender("http://127.0.0.1:8080", "demo-model")
        cases = (
            (
                [{"id": 1, "text": "安全文本", "context": "api_key=TESTONLY_CTX_SECRET_888"}],
                "NON_EMPTY_CONTEXT_FORBIDDEN",
            ),
            (
                [{"id": 1, "text": "安全文本", "context": "", "extra": "leak"}],
                "UNDECLARED_ROW_FIELD",
            ),
            (
                [{"id": 1, "text": 123, "context": ""}],
                "INVALID_ROW_TEXT",
            ),
            (
                [{"id": 1, "text": "第一条", "context": ""}, {"id": 1, "text": "第二条", "context": ""}],
                "DUPLICATE_ROW_ID",
            ),
        )
        with mock.patch.object(local_llm, "loopback_request_json") as m_req:
            for bad_body, expected_err in cases:
                with self.subTest(expected_err=expected_err), self.assertRaisesRegex(ValueError, expected_err):
                    sender.send(bad_body)
            self.assertEqual(m_req.call_count, 0)

    def test_bad_model_replies_write_zero_candidates(self) -> None:
        bad_replies = (
            '{"candidate_ids": [99], "review_ids": []}',
            '{"candidate_ids": [1, 1], "review_ids": []}',
            '{"candidate_ids": [1], "review_ids": [1]}',
            '{"candidate_ids": [1], "review_ids": [], "summary": "模型转述"}',
            "这里是模型自由发挥的自然语言转述",
        )
        for idx, reply_text in enumerate(bad_replies, start=1):
            case_dir = self.work / f"bad-{idx}"
            case_dir.mkdir()
            zip_path = case_dir / "demo.zip"
            db_path = case_dir / "review.sqlite"
            _build_demo_zip(zip_path, ["我长期偏好本地优先。"])
            with _MockServer(_llm_handler(lambda _, rt=reply_text: rt)) as srv:
                err = io.StringIO()
                with redirect_stderr(err):
                    code = local_llm.main(
                        [
                            "screen",
                            "--root",
                            str(case_dir),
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
                            "--endpoint",
                            srv.url,
                            "--model",
                            "demo-model",
                        ]
                    )
                self.assertEqual(code, 1, reply_text)
                if db_path.exists():
                    self.assertEqual(pending(db_path, allowed_root=case_dir, include_decided=True), [])

    def test_valid_loopback_keeps_verbatim_and_blocks_p3_secret_before_send(self) -> None:
        zip_path = self.work / "demo.zip"
        db_path = self.work / "review.sqlite"
        secret_msg = "api_key=TESTONLY_DEMO_SECRET_99999"
        _build_demo_zip(zip_path, ["我长期偏好纯文本。", "不确定要不要建周报。", secret_msg])
        self.assertFalse(is_safe_for_screening(secret_msg))

        with _MockServer(_llm_handler(lambda _: '{"candidate_ids":[1],"review_ids":[2]}')) as srv:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = local_llm.main(
                    [
                        "screen",
                        "--root",
                        str(self.work),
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
                        "--endpoint",
                        srv.url,
                        "--model",
                        "demo-model",
                    ]
                )
            self.assertEqual(code, 0, err.getvalue())
            res = json.loads(out.getvalue())["result"]
            self.assertEqual((res["processed"], res["blocked"], res["added"]), (3, 1, 2))
            self.assertTrue(res["local_loopback_only"])
            self.assertFalse(res["vault_written"])
            # Secret must NEVER have been sent to the loopback server
            for req in srv.requests:
                self.assertNotIn("TESTONLY_DEMO_SECRET_99999", str(req["body"]))
            rows = pending(db_path, allowed_root=self.work, include_decided=True)
            self.assertEqual({r["text"] for r in rows}, {"我长期偏好纯文本。", "不确定要不要建周报。"})


class ReviewUITests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = _make_work_root()
        self.addCleanup(_cleanup_work_root, self.work)
        self.zip_path = self.work / "ui_demo.zip"
        self.db_path = self.work / "ui_review.sqlite"
        _build_demo_zip(self.zip_path, ["我长期偏好人工逐项审核。", "不确定是否调整目录。"])
        with redirect_stdout(io.StringIO()):
            rc = closeout_cli.main(
                [
                    "screen",
                    "--root",
                    str(self.work),
                    "--db",
                    str(self.db_path),
                    "--provider",
                    "export",
                    "--thread",
                    "conv-1",
                    "--input",
                    str(self.zip_path),
                    "--conversation",
                    "conv-1",
                    "--keyword",
                    "长期偏好",
                    "--review-keyword",
                    "不确定",
                ]
            )
        self.assertEqual(rc, 0)
        with redirect_stdout(io.StringIO()) as out:
            closeout_cli.main(["inspect-export", "--root", str(self.work), "--file", str(self.zip_path)])
        self.src_sha = json.loads(out.getvalue())["result"]["digest"]

    def test_state_machine_enforces_inspect_before_decide_and_isolated_export(self) -> None:
        sm = review_ui.ReviewUIStateMachine(str(self.work), str(self.db_path))
        self.assertEqual(sm.counts()["pending"], 2)
        self.assertFalse(sm.is_current_inspected())
        with self.assertRaisesRegex(ReviewError, "INSPECTION_REQUIRED"):
            sm.decide_current("approved", note="skip inspect")
        inspected = sm.inspect_current()
        self.assertIn("我长期偏好", str(inspected["text"]))
        self.assertTrue(sm.is_current_inspected())
        dec = sm.decide_current("approved", note="UI 状态机演练")
        self.assertFalse(dec["vault_written"])
        self.assertEqual(sm.counts()["approved"], 1)

        out_dir = self.work / "ui_export"
        exp = sm.export_approved(str(out_dir), self.src_sha)
        self.assertFalse(exp["vault_written"])
        self.assertTrue(Path(str(exp["markdown_path"])).is_file())

    def test_headless_fallback_when_tk_unavailable(self) -> None:
        err = io.StringIO()
        with mock.patch("tkinter.Tk", side_effect=RuntimeError("no display")):
            with redirect_stderr(err):
                code = review_ui.launch_tk_ui(str(self.work), str(self.db_path))
        self.assertEqual(code, 2)
        payload = json.loads(err.getvalue())
        self.assertEqual(payload["error"], "GUI_UNAVAILABLE")
        self.assertIn("closeout.cli review-list", payload["fallback_cli"])

    def test_windows_tkinter_widget_state_smoke(self) -> None:
        try:
            import tkinter as tk

            root = tk.Tk()
        except Exception as exc:
            self.skipTest(f"Tkinter unavailable: {exc}")
        root.withdraw()
        try:
            sm = review_ui.ReviewUIStateMachine(str(self.work), str(self.db_path))
            widgets = review_ui.build_tk_window(sm, root)
            self.assertEqual(str(widgets["btn_approve"]["state"]), "disabled")
            self.assertEqual(str(widgets["btn_reject"]["state"]), "disabled")
            widgets["on_inspect"]()
            self.assertEqual(str(widgets["btn_approve"]["state"]), "normal")
            self.assertEqual(str(widgets["btn_reject"]["state"]), "normal")
        finally:
            root.destroy()


def _syncthing_handler(
    api_key: str,
    *,
    redirect: bool = False,
    status_obj: dict[str, object] | None = None,
    comp_obj: dict[str, object] | None = None,
):
    default_status: dict[str, object] = {"state": "idle", "needBytes": 0, "needItems": 0}
    default_comp: dict[str, object] = {"completion": 100}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, obj: object) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            self.requests_log.append(
                {"method": "GET", "path": self.path, "key": self.headers.get("X-API-Key")}
            )
            if redirect:
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:1/nope")
                self.end_headers()
                return
            if self.headers.get("X-API-Key") != api_key:
                self._send_json(403, {"error": "forbidden"})
                return
            if self.path == "/rest/system/ping":
                self._send_json(200, {"ping": "pong"})
            elif self.path.startswith("/rest/db/status?folder="):
                self._send_json(200, status_obj if status_obj is not None else default_status)
            elif self.path.startswith("/rest/db/completion?folder="):
                self._send_json(200, comp_obj if comp_obj is not None else default_comp)
            else:
                self._send_json(404, {"error": "not_found"})

    def factory(requests_log: list[dict[str, object]]):
        return type("BoundSyncthingHandler", (Handler,), {"requests_log": requests_log})

    return factory


class SyncthingAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = _make_work_root()
        self.addCleanup(_cleanup_work_root, self.work)
        self.api_key = "DEMO_FAKE_ST_KEY_012345"
        self.key_file = self.work / "st-key.txt"
        self.key_file.write_text(self.api_key + "\n", encoding="utf-8")

    def test_readonly_get_only_and_key_never_echoed(self) -> None:
        with _MockServer(_syncthing_handler(self.api_key)) as srv:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = syncthing_adapter.main(
                    ["--endpoint", srv.url, "--api-key-file", str(self.key_file), "--folder", "demo-kb"]
                )
            self.assertEqual(code, 0, err.getvalue())
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["status"], "PASS")
            self.assertTrue(payload["read_only"])
            self.assertEqual(payload["completion_pct"], 100.0)
            self.assertNotIn(self.api_key, out.getvalue())
            self.assertNotIn(self.api_key, err.getvalue())
            self.assertTrue(all(r["method"] == "GET" and r["key"] == self.api_key for r in srv.requests))

    def test_redirect_and_bad_endpoints_rejected(self) -> None:
        with _MockServer(_syncthing_handler(self.api_key, redirect=True)) as srv:
            with self.assertRaisesRegex(LoopbackError, "REDIRECT_FORBIDDEN"):
                syncthing_adapter.query_syncthing_folder(srv.url, str(self.key_file), "demo-kb")
            self.assertEqual(len(srv.requests), 1)

        with self.assertRaises(LoopbackError):
            syncthing_adapter.query_syncthing_folder("http://192.0.2.1:8384", str(self.key_file), "demo-kb")
        with self.assertRaisesRegex(LoopbackError, "INVALID_FOLDER_ID"):
            syncthing_adapter.query_syncthing_folder("http://127.0.0.1:8384", str(self.key_file), "bad/id")
        with self.assertRaisesRegex(LoopbackError, "UNC_PATH_REJECTED"):
            syncthing_adapter.query_syncthing_folder("http://127.0.0.1:8384", r"\\192.0.2.1\share\key.txt", "demo-kb")

    def test_syncthing_rejects_reflected_key_empty_error_and_invalid_numbers(self) -> None:
        # 1) Reflected secret in `state` is rejected and NEVER echoed in stdout/stderr
        with _MockServer(_syncthing_handler(self.api_key, status_obj={"state": self.api_key, "needBytes": 0, "needItems": 0})) as srv:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = syncthing_adapter.main(
                    ["--endpoint", srv.url, "--api-key-file", str(self.key_file), "--folder", "demo-kb"]
                )
            self.assertEqual(code, 1)
            self.assertIn("INVALID_SYNCTHING_STATUS", err.getvalue())
            self.assertNotIn(self.api_key, out.getvalue())
            self.assertNotIn(self.api_key, err.getvalue())

        # 2) Empty status or empty completion object -> INVALID_SYNCTHING_STATUS
        for st_obj, cp_obj in (
            ({}, {"completion": 100}),
            ({"state": "idle", "needBytes": 0, "needItems": 0}, {}),
            ({"state": "idle", "needBytes": -1, "needItems": 0}, {"completion": 100}),
            ({"state": "idle", "needBytes": 0, "needItems": False}, {"completion": 100}),
            ({"state": "idle", "needBytes": 0, "needItems": 0}, {"completion": 101}),
            ({"state": "idle", "needBytes": 0, "needItems": 0}, {"completion": -1}),
            ({"state": "idle", "needBytes": 0, "needItems": 0}, {"completion": "100"}),
        ):
            with self.subTest(st=st_obj, cp=cp_obj):
                with _MockServer(_syncthing_handler(self.api_key, status_obj=st_obj, comp_obj=cp_obj)) as srv:
                    with self.assertRaisesRegex(LoopbackError, "INVALID_SYNCTHING_STATUS"):
                        syncthing_adapter.query_syncthing_folder(srv.url, str(self.key_file), "demo-kb")

        # 3) state="error" with zero pending counts MUST return FAIL (exit 1), never PASS
        with _MockServer(_syncthing_handler(self.api_key, status_obj={"state": "error", "needBytes": 0, "needItems": 0})) as srv:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = syncthing_adapter.main(
                    ["--endpoint", srv.url, "--api-key-file", str(self.key_file), "--folder", "demo-kb"]
                )
            self.assertEqual(code, 1)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["status"], "FAIL")
            self.assertEqual(payload["reason"], "SYNCTHING_FOLDER_ERROR")

        # 4) state="syncing" with zero pending counts MUST return WARN / SYNC_PENDING
        with _MockServer(_syncthing_handler(self.api_key, status_obj={"state": "syncing", "needBytes": 0, "needItems": 0})) as srv:
            res = syncthing_adapter.query_syncthing_folder(srv.url, str(self.key_file), "demo-kb")
            self.assertEqual(res["status"], "WARN")
            self.assertEqual(res["reason"], "SYNC_PENDING")

    def test_windows_real_junction_key_file_rejected(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows junction test requires Windows")
        real_dir = self.work / "real-key-dir"
        real_dir.mkdir()
        (real_dir / "st-key.txt").write_text(self.api_key, encoding="utf-8")
        junc = self.work / "junc-key-dir"
        mk = subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(real_dir)], capture_output=True, text=True)
        if mk.returncode != 0:
            self.skipTest(f"mklink /J unavailable: {mk.returncode}")
        try:
            with self.assertRaisesRegex(LoopbackError, "UNSAFE_LINK_DETECTED"):
                syncthing_adapter.query_syncthing_folder("http://127.0.0.1:8384", str(junc / "st-key.txt"), "demo-kb")
        finally:
            subprocess.run(["cmd", "/c", "rmdir", str(junc)], capture_output=True)
            self.assertFalse(junc.exists())


class CoreIsolationStaticTests(unittest.TestCase):
    def test_core_packages_never_import_extras(self) -> None:
        for pkg in ("closeout", "ops", "g1", "offline"):
            for py in sorted((REPO_ROOT / pkg).rglob("*.py")):
                tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            self.assertNotEqual(alias.name.split(".")[0], "extras", str(py))
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        self.assertNotEqual(node.module.split(".")[0], "extras", str(py))


if __name__ == "__main__":
    unittest.main()
