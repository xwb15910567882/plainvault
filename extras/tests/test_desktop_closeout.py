import json
from pathlib import Path
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from extras.desktop_sources import discover, read_selected, SourceError
from extras.desktop_review import list_excluded, inspect_excluded, resolve_excluded, decide_batch, export_desktop_batch, inspect_review_row
from closeout.store import process_incremental, pending, get_bookmark, CloseoutError

def jlines(*rows):
    return "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)+"\n"

class DesktopCloseoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=os.environ.get("PLAINVAULT_TEST_ROOT", str(Path.cwd().parent)))
        self.base=Path(self.tmp.name)
        self.work=self.base/"isolated"
        self.work.mkdir()
        self.db=self.work/"review.sqlite"
        self.codex=self.base/"sessions"
        self.codex.mkdir()
        self.agy=self.base/"brain"
        self.agy.mkdir()
        self.dsh=self.base/"dsh"/"sessions"
        self.dsh.mkdir(parents=True)
        self.tid="12345678-1234-1234-1234-123456789abc"
    def tearDown(self): self.tmp.cleanup()
    def source(self,provider,rows=None):
        if provider=="codex":
            p=self.codex/"2026"/"12"/"26"/f"rollout-2026-12-26T00-00-00-{self.tid}.jsonl"
            data=jlines({"type":"session_meta","payload":{"id":self.tid}},{"type":"event_msg","payload":{"type":"user_message","message":"收工"}},{"type":"event_msg","payload":{"type":"user_message","message":"长期喜欢中文"}})
        elif provider=="agy":
            p=self.agy/self.tid/".system_generated"/"logs"/"transcript.jsonl"
            data=jlines({"type":"USER_INPUT","source":"USER_EXPLICIT","status":"DONE","step_index":1,"created_at":"2026-12-26T00:00:00Z","content":"<USER_REQUEST>\n长期喜欢中文\n</USER_REQUEST>"})
        else:
            p=self.dsh/"workspace"/self.tid/"session.v4.jsonl"
            data=jlines({"type":"session","id":self.tid},{"type":"user/message","seq":1,"data":{"source":{"kind":"user"},"content":[{"type":"text","text":"长期喜欢中文"}]}})
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text(data,encoding="utf-8")
        return p
    def test_three_sources_explicit_selection_and_metadata_only(self):
        for provider,root in [("codex",self.codex),("agy",self.agy),("dsh",self.dsh)]:
            self.source(provider)
            with patch.object(Path,"open",side_effect=AssertionError("discovery opened body")):
                infos=discover(provider,root,1)
            self.assertEqual(len(infos),1)
            self.assertEqual(infos[0].thread,self.tid)
            self.assertIn("长期喜欢中文",[t for _,t in read_selected(infos[0],root)])
    def test_change_and_wrong_root_rejected(self):
        p=self.source("codex")
        item=discover("codex",self.codex,1)[0]
        with self.assertRaises(SourceError): read_selected(item,self.dsh)
        p.write_text("changed",encoding="utf-8")
        with self.assertRaises(SourceError): read_selected(item,self.codex)
        with self.assertRaises(SourceError): discover("codex",self.base,1)
    def test_hardlink_ignored_or_rejected(self):
        p=self.source("codex")
        try: os.link(p,self.base/"other")
        except OSError: self.skipTest("no hardlinks")
        with self.assertRaises(SourceError): discover("codex",self.codex,1)
    def test_exclusion_and_resume_and_review(self):
        rows=[("a","收工"),("b","长期喜欢中文"),("c","长期阅读英语"),("d","密码: FAKE_ONLY")]
        select=lambda msgs:["待确认" if "中文" in x else None for x in msgs]
        a=process_incremental(self.db,"codex",self.tid,rows,select,allowed_root=self.work,capture_excluded=True)
        self.assertEqual(a.added,1)
        self.assertEqual(process_incremental(self.db,"codex",self.tid,rows,select,allowed_root=self.work,capture_excluded=True).added,0)
        exc=list_excluded(self.work,self.db)
        self.assertEqual({x["reason"] for x in exc},{"selector","privacy"})
        self.assertNotIn(b"FAKE_ONLY",self.db.read_bytes())
        safe=next(x for x in exc if x["reason"]=="selector")
        private=next(x for x in exc if x["reason"]=="privacy")
        self.assertEqual(inspect_excluded(safe,rows,source_provider="codex",source_thread=self.tid),"长期阅读英语")
        with self.assertRaises(ValueError): inspect_excluded(safe,[("c","changed")],source_provider="codex",source_thread=self.tid)
        with self.assertRaises(ValueError): resolve_excluded(self.work,self.db,private,rows,recover=True,source_provider="codex",source_thread=self.tid)
        resolve_excluded(self.work,self.db,safe,rows,recover=True,source_provider="codex",source_thread=self.tid)
        self.assertEqual(len(pending(self.db,allowed_root=self.work)),2)
        items=pending(self.db,allowed_root=self.work)
        with self.assertRaises(ValueError): decide_batch(self.work,self.db,[(items[0]["fingerprint"],"approved")],set())
        decide_batch(self.work,self.db,[(items[0]["fingerprint"],"approved"),(items[1]["fingerprint"],"rejected")],{i["fingerprint"]:inspect_review_row(self.work,self.db,i["fingerprint"])[1] for i in items})
        self.assertEqual(pending(self.db,allowed_root=self.work),[])
    def test_failed_classifier_transaction_preserves_bookmark_and_pointers(self):
        rows=[("a","收工"),("b","长期喜欢中文")]
        process_incremental(self.db,"codex",self.tid,rows,lambda xs:["待确认"],allowed_root=self.work,capture_excluded=True)
        before=get_bookmark(self.db,"codex",self.tid,allowed_root=self.work)
        with self.assertRaises(CloseoutError):
            process_incremental(self.db,"codex",self.tid,rows+[("c","密码: FAKE_ONLY"),("d","长期阅读英语")],lambda xs:[],allowed_root=self.work,capture_excluded=True)
        self.assertEqual(get_bookmark(self.db,"codex",self.tid,allowed_root=self.work),before)
        self.assertEqual(list_excluded(self.work,self.db),[])
    def test_export_only_new_approved_candidates(self):
        rows=[("a","收工"),("b","长期喜欢中文"),("c","长期阅读英语")]
        process_incremental(self.db,"codex",self.tid,rows,lambda xs:["待核"]*len(xs),allowed_root=self.work,capture_excluded=True)
        items=pending(self.db,allowed_root=self.work)
        first,second=items
        decide_batch(self.work,self.db,[(first["fingerprint"],"approved")],{first["fingerprint"]:inspect_review_row(self.work,self.db,first["fingerprint"])[1]})
        result=export_desktop_batch(self.work,self.db)
        data=json.loads(Path(result["json_path"]).read_text(encoding="utf-8"))
        self.assertEqual([i["content"] for i in data["candidates"]],["长期喜欢中文"])
        with self.assertRaises(ValueError): export_desktop_batch(self.work,self.db)
        decide_batch(self.work,self.db,[(second["fingerprint"],"approved")],{second["fingerprint"]:inspect_review_row(self.work,self.db,second["fingerprint"])[1]})
        result=export_desktop_batch(self.work,self.db)
        data=json.loads(Path(result["json_path"]).read_text(encoding="utf-8"))
        self.assertEqual([i["content"] for i in data["candidates"]],["长期阅读英语"])

    def test_no_opt_in_means_no_exclusion_table(self):
        rows=[("a","收工"),("b","长期喜欢中文")]
        process_incremental(self.db,"codex",self.tid,rows,lambda xs:[None],allowed_root=self.work)
        self.assertEqual(list_excluded(self.work,self.db),[])
        import sqlite3
        with __import__("contextlib").closing(sqlite3.connect(self.db)) as cx:
            self.assertIsNone(cx.execute("SELECT name FROM sqlite_master WHERE name='desktop_excluded'").fetchone())

    def test_controller_requires_selected_sessions_and_separate_work(self):
        from extras.desktop_closeout import DesktopController
        self.source("codex")
        controller=DesktopController(self.work)
        with self.assertRaises(ValueError): controller.screen([])
        sessions=controller.refresh({"codex":self.codex},days=1)
        self.assertEqual(len(sessions),1)
        self.assertEqual(controller.screen([sessions[0]],initial_choices={("codex",self.tid):"START"})[0].added,1)
        self.assertEqual(len(controller.pending()),1)
        with self.assertRaises(ValueError): controller.refresh({"codex":self.work},days=1)
        with self.assertRaises(ValueError): DesktopController(self.codex).refresh({"codex":self.codex},days=1)
    def test_compressed_dsh_requires_explicit_node_and_roundtrip(self):
        import subprocess
        original=self.source("dsh")
        node=os.environ.get("PLAINVAULT_TEST_NODE")
        if not node: self.skipTest("explicit optional Node runtime not configured")
        proc=subprocess.run([node,"-e","process.stdout.write(require('node:zlib').zstdCompressSync(require('node:fs').readFileSync(0)))"],input=original.read_bytes(),stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=15)
        if proc.returncode: self.skipTest("Node zstd unavailable")
        compressed=original.with_suffix(".jsonl.zstd")
        # Use exact expected filename, remove only test-owned uncompressed fixture.
        compressed=original.parent/"session.v4.jsonl.zstd"
        compressed.write_bytes(proc.stdout); original.unlink()
        item=discover("dsh",self.dsh,1)[0]
        with self.assertRaisesRegex(SourceError,"REQUIRES_EXPLICIT_NODE"): read_selected(item,self.dsh)
        self.assertEqual(read_selected(item,self.dsh,node_path=Path(node)),[("1","长期喜欢中文")])
    def test_long_codex_log_bounded_and_original_preserved(self):
        p=self.source("codex")
        with p.open("a",encoding="utf-8") as h:
            for _ in range(8):
                h.write(jlines({"type":"event_msg","payload":{"type":"tool_output","body":"x"*300000}}))
        self.assertGreater(p.stat().st_size,2*1024*1024)
        info=discover("codex",self.codex,1)[0]
        self.assertEqual([t for _,t in read_selected(info,self.codex)],["收工","长期喜欢中文"])
    def test_duplicate_dsh_thread_fails_closed(self):
        p=self.source("dsh")
        other=self.dsh/"workspace2"/self.tid/"session.v4.jsonl"
        other.parent.mkdir(parents=True)
        other.write_bytes(p.read_bytes())
        with self.assertRaisesRegex(SourceError,"DUPLICATE_SESSION_ID"): discover("dsh",self.dsh,1)
    def test_privacy_recovery_blocked_and_export_no_saved_secret(self):
        rows=[("a","收工"),("b","密码: FAKE_ONLY"),("c","长期阅读英语")]
        process_incremental(self.db,"codex",self.tid,rows,lambda xs:[None],allowed_root=self.work,capture_excluded=True)
        p=next(x for x in list_excluded(self.work,self.db) if x["reason"]=="privacy")
        with self.assertRaises(ValueError): resolve_excluded(self.work,self.db,p,rows,recover=True,source_provider="codex",source_thread=self.tid)
        resolve_excluded(self.work,self.db,p,rows,recover=False,source_provider="codex",source_thread=self.tid)
        self.assertNotIn(b"FAKE_ONLY",self.db.read_bytes())
    def test_desktop_bare_secret_not_sent_saved_or_previewed(self):
        from extras.desktop_closeout import DesktopController
        p=self.source("codex")
        fake="sk-FAKE_ONLY_123456789"
        with p.open("a",encoding="utf-8") as h:
            h.write(jlines({"type":"event_msg","payload":{"type":"user_message","message":fake}}))
        c=DesktopController(self.work)
        item=c.refresh({"codex":self.codex})[0]
        captured=[]
        def pick(xs):
            captured.extend(xs)
            return ["待核"]*len(xs)
        c.screen([item],selector=pick,initial_choices={("codex",self.tid):"START"})
        self.assertNotIn(fake,captured)
        self.assertNotIn(fake.encode(),c.db.read_bytes())
        self.assertNotIn(fake,c.preview(item))
    def test_gui_widgets_build_without_reading_or_scanning(self):
        import tkinter as tk
        from extras.desktop_closeout import launch
        try: root=tk.Tk();root.withdraw()
        except tk.TclError: self.skipTest("GUI unavailable")
        try:
            with patch("tkinter.Tk",return_value=root), patch.object(root,"mainloop",return_value=None), patch("extras.desktop_closeout.discover",side_effect=AssertionError("unasked discovery")):
                launch()
            def widgets(w):
                for ch in w.winfo_children():
                    yield ch
                    yield from widgets(ch)
            captions=[w.cget("text") for w in widgets(root) if "text" in w.keys()]
            for caption in ("刷新会话","预览所选","开始筛选","审核待确认","抽查排除","导出本批"):
                self.assertIn(caption,captions)
        finally: root.destroy()
    def test_dsh_short_native_session_identifier(self):
        self.tid="session-44444444"
        self.source("dsh")
        infos=discover("dsh",self.dsh,1)
        self.assertEqual(len(infos),1)
        self.assertEqual(read_selected(infos[0],self.dsh),[("1","长期喜欢中文")])
    def test_old_exclusion_exact_relookup_requires_authorized_root(self):
        from extras.desktop_closeout import DesktopController
        p=self.source("codex")
        c=DesktopController(self.work)
        item=c.refresh({"codex":self.codex})[0]
        c.screen([item],selector=lambda xs:[None]*len(xs),initial_choices={("codex",self.tid):"START"})
        ptr=c.exclusions()[0]
        old=time.time()-86400*15
        os.utime(p,(old,old))
        self.assertEqual(c.refresh({"codex":self.codex}),[])
        self.assertEqual(c.inspected_pointer(ptr)[0],"长期喜欢中文")
    def test_rejects_unexpected_sqlite_trigger(self):
        import sqlite3
        from contextlib import closing
        from extras.desktop_closeout import DesktopController
        c=DesktopController(self.work); self.source("codex")
        item=c.refresh({"codex":self.codex})[0]; c.screen([item],initial_choices={("codex",self.tid):"START"})
        with closing(sqlite3.connect(c.db)) as cx,cx:
            cx.execute("CREATE TRIGGER bad AFTER INSERT ON review_decision BEGIN UPDATE review_decision SET decision='approved'; END")
        with self.assertRaisesRegex(ValueError,"UNEXPECTED_DB_SCHEMA"):
            c.pending()
    def test_synthetic_gui_workflow_and_responsive_screening(self):
        import tkinter as tk
        import threading
        from extras.desktop_closeout import launch, DesktopController
        self.source("codex")
        try: root=tk.Tk();root.withdraw()
        except tk.TclError: self.skipTest("GUI unavailable")
        gate=threading.Event(); started=threading.Event()
        original=DesktopController.screen
        def slow(c,*args,**kw):
            started.set()
            if not gate.wait(2): raise RuntimeError("screening blocked GUI")
            return original(c,*args,**kw)
        def widgets(w):
            for ch in w.winfo_children():
                yield ch
                yield from widgets(ch)
        def button(parent,caption):
            return next(w for w in widgets(parent) if "text" in w.keys() and w.cget("text")==caption and hasattr(w,"invoke"))
        def spin_until(pred,seconds=8):
            until=time.monotonic()+seconds
            while not pred() and time.monotonic()<until:
                root.update();time.sleep(.02)
            self.assertTrue(pred())
        try:
            with patch("tkinter.Tk",return_value=root),patch.object(root,"mainloop",return_value=None),patch("tkinter.filedialog.askdirectory",side_effect=[str(self.work),str(self.codex)]),patch("tkinter.messagebox.askyesno",return_value=True),patch("tkinter.messagebox.showwarning",side_effect=AssertionError("unexpected GUI warning")),patch.object(DesktopController,"screen",slow):
                launch()
                chooses=[w for w in widgets(root) if "text" in w.keys() and w.cget("text")=="选择" and hasattr(w,"invoke")]
                chooses[0].invoke();chooses[1].invoke();button(root,"刷新会话").invoke()
                lst=next(w for w in widgets(root) if isinstance(w,tk.Listbox))
                self.assertEqual(lst.size(),1);lst.selection_set(0)
                button(root,"开始筛选").invoke()
                spin_until(started.is_set);gate.set()
                spin_until(lambda:any(isinstance(w,tk.Toplevel) for w in root.winfo_children()))
                win=next(w for w in root.winfo_children() if isinstance(w,tk.Toplevel))
                review=next(w for w in widgets(win) if isinstance(w,tk.Listbox))
                review.selection_set(0);button(win,"查看原话").invoke();button(win,"待写入候选").invoke();button(win,"完成本批审核").invoke()
                button(root,"导出本批").invoke()
                self.assertEqual(len(list((self.work/"exports").glob("*.json"))),1)
        finally:
            gate.set()
            root.destroy()