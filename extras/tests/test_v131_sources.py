"""V1.3.1 synthetic native source/provenance tests; no client/profile reads."""
import dataclasses
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from closeout.readers import parse_codex_rollout
from extras import desktop_sources as s

TID="12345678-1234-1234-1234-123456789abc"
OTHER="abcdefab-1234-1234-1234-123456789abc"


def lines(*rows):
    return ("\n".join(json.dumps(x,ensure_ascii=False) for x in rows)+"\n").encode("utf-8")


def header(tid=TID):
    return {"type":"session_meta","payload":{"id":tid}}


def event(text,**extra):
    return {"type":"event_msg","payload":{"type":"user_message","message":text,**extra}}


def response(text,**extra):
    return {"type":"response_item","payload":{"type":"message","role":"user",
            "content":[{"type":"input_text","text":text}],**extra}}


def native(*rows):
    return parse_codex_rollout(lines(*rows),thread_id=TID,strict_native=True)


class NativeTests(unittest.TestCase):
    def test_explicit_event_authority_not_agents_response_and_repeated_native_event(self):
        rows=native(header(),response("# AGENTS.md injected"),event("same"),response("same"),
                    event("same"),response("same"),event("<literal user words>"))
        self.assertEqual(rows,[("msg:3","same"),("msg:5","same"),("msg:7","<literal user words>")])

    def test_pair_response_before_explicit_event_preserves_event_identity(self):
        self.assertEqual(native(header(),response("same"),event("same")),[("msg:3","same")])

    def test_exactly_one_first_header_bound_to_selected_thread(self):
        for records in [(event("a"),),(header(OTHER),event("a")),
                     (header(),header(),event("a")),(event("a"),header())]:
            with self.subTest(records=records),self.assertRaises(ValueError):
                native(*records)

    def test_response_without_authoritative_user_event_never_original(self):
        with self.assertRaises(ValueError):
            native(header(),response("possibly injected non-verbatim text"))

    def test_missing_original_unknown_multimedia_or_unterminated_line_stops(self):
        cases=[lines(header(),event("a",images=["fake"])),
               lines(header(),event("a",local_images=["fake"])),
               lines(header(),event(None)),
               lines(header(),event("a"),response("a",content=[{"type":"input_text","text":"a"},{"type":"input_image","image_url":"fake"}])),
               lines(header(),{"type":"unknown_native_format","payload":{}}),
               lines(header(),event("a"))[:-1],
               lines(header(),event("a"))+b'{"type":']
        for raw in cases:
            with self.subTest(raw_len=len(raw)),self.assertRaises(ValueError):
                parse_codex_rollout(raw,thread_id=TID,strict_native=True)

    def test_unknown_explicit_content_fields_and_singular_media_stop(self):
        for extra in ({"image_url":"fake"}, {"content":[{"type":"image"}]}, {"future_media_payload":{"unknown":"fake"}}):
            with self.subTest(extra=extra),self.assertRaises(ValueError):
                native(header(),event("text",**extra))

    def test_legacy_explicit_rollout_defaults_compatible(self):
        self.assertEqual(parse_codex_rollout(lines(event("a"),response("a"),event("a"))),[("msg:1","a")])


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=os.environ.get("PLAINVAULT_TEST_ROOT",str(Path.cwd().parent)))
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/"sessions"
        self.src=self.root/"2026"/"12"/"26"/f"rollout-2026-12-26T00-00-00-{TID}.jsonl"
        self.src.parent.mkdir(parents=True)
        self.src.write_bytes(lines(header(),event("fictitious")))
        self.info=s.discover("codex",self.root,target_thread=TID)[0]

    def test_lexical_refusal_never_touches_disk(self):
        for bad in (r"\\server\share\sessions",r"//server/share/sessions",r"/\server\share\sessions",
                    r"\\?\C:\fake",r"C:\fake\file.jsonl:secret",r"C:relative",
                    r"C:\fake\..\sessions",r"C:\fake\NUL",r"C:\fake\name."):
            with self.subTest(bad=bad),patch.object(Path,"lstat",side_effect=AssertionError("filesystem access")), \
                 patch.object(Path,"resolve",side_effect=AssertionError("filesystem access")), \
                 self.assertRaises(s.SourceError):
                s.validate_source_path(bad)

    def test_forged_selection_rejects_remote_or_wrong_root_before_any_io(self):
        paths=[Path(r"\\server\share\sessions\rollout.jsonl"),self.src.parent.parent/"foreign.jsonl"]
        for bad in paths:
            forged=dataclasses.replace(self.info,path=bad)
            with self.subTest(path=str(bad)),patch.object(Path,"lstat",side_effect=AssertionError("filesystem access")), \
                 patch.object(Path,"resolve",side_effect=AssertionError("filesystem access")), \
                 self.assertRaises(s.SourceError):
                s.read_selected(forged,self.root)

    def test_remote_mapped_drive_refused_before_lstat(self):
        with patch.object(s,"_drive_type",return_value=4),patch.object(Path,"lstat",side_effect=AssertionError("filesystem access")), self.assertRaises(s.SourceError):
            s.assert_local_source_path(self.root)

    def test_drive_rechecked_between_selection_and_file_read(self):
        # A drive mapping may change after discovery. The root check alone
        # cannot authorize later reads of the selected path.
        with patch.object(s,"_drive_type",side_effect=[3,3,4]),patch.object(Path,"lstat",side_effect=AssertionError("filesystem access")),self.assertRaises(s.SourceError):
            s.read_selected(self.info,self.root)

    def test_lexical_reserved_names_with_spaces_before_suffix(self):
        with self.assertRaises(s.SourceError):
            s.validate_source_path(r"C:\fake\NUL .txt")

    def test_directory_replaced_while_file_same_inode_rejected(self):
        before=s._identity(self.src.stat())
        old=self.src.parent.with_name("original-day")
        self.src.parent.rename(old)
        self.src.parent.mkdir()
        (old/self.src.name).rename(self.src)
        self.assertEqual(before,s._identity(self.src.stat()))
        with self.assertRaises(s.SourceError):
            s.read_selected(self.info,self.root)

    def test_selected_new_native_source_requires_header_and_matching_file(self):
        self.assertEqual(s.read_selected(self.info,self.root),[("msg:2","fictitious")])
        for data in (lines(event("no header")),lines(header(OTHER),event("wrong thread"))):
            self.src.write_bytes(data)
            item=s.discover("codex",self.root,target_thread=TID)[0]
            with self.assertRaises(s.SourceError):
                s.read_selected(item,self.root)

    def test_dsh_partial_line_or_multimedia_is_not_silently_dropped(self):
        root=self.root.parent/"dsh"/"sessions"
        p=root/"workspace"/TID/"session.v4.jsonl"
        p.parent.mkdir(parents=True)
        head={"type":"session","id":TID}
        row={"type":"user/message","seq":1,"data":{"source":{"kind":"user"},"content":[{"type":"text","text":"sample"}]}}
        for data in (lines(head,row)[:-1], lines(head,{"type":"user/message","seq":1,
              "data":{"source":{"kind":"user"},"content":[{"type":"image","url":"fake"}]}})):
            p.write_bytes(data)
            item=s.discover("dsh",root,target_thread=TID)[0]
            with self.assertRaises(s.SourceError):
                s.read_selected(item,root)

    def test_decompress_timeout_terminates_blocked_stdout(self):
        node=self.root.parent/"node.exe"
        node.write_bytes(b"synthetic not executable")
        stopped=threading.Event()
        class Blocked:
            def read(self,n):
                stopped.wait(2)
                return b""
            def close(self): pass
        class Process:
            stdin=io.BytesIO()
            stdout=Blocked()
            def poll(self):return -1 if stopped.is_set() else None
            def kill(self):stopped.set()
            def wait(self,timeout=None):return -1 if stopped.is_set() else 0
        with patch.object(s,"DSH_TIMEOUT_SECONDS",.03),patch.object(s.subprocess,"Popen",return_value=Process()),self.assertRaisesRegex(s.SourceError,"DSH_ZSTD_FAILED"):
            s._decompress(b"compressed synthetic",node,12)
        self.assertTrue(stopped.is_set())

    def test_bounded_decompress_terminates_oversized_stdout(self):
        node=self.root.parent/"node.exe"
        node.write_bytes(b"synthetic not executable")
        class Process:
            def __init__(self):
                self.stdin=io.BytesIO()
                self.stdout=io.BytesIO(b"x"*1000)
                self.killed=False
                self.returncode=0
            def poll(self): return None if not self.killed else -1
            def kill(self): self.killed=True
            def wait(self,timeout=None): return self.returncode
        process=Process()
        with patch.object(s.subprocess,"Popen",return_value=process) as launch, self.assertRaisesRegex(s.SourceError,"DSH_ZSTD_LIMIT"):
            s._decompress(b"compressed synthetic",node,12)
        self.assertTrue(process.killed)
        kwargs=launch.call_args.kwargs
        self.assertFalse(kwargs["shell"])
        self.assertNotIn("NODE_OPTIONS",kwargs["env"])
        self.assertNotIn("PATH",kwargs["env"])


if __name__=="__main__":
    unittest.main()
