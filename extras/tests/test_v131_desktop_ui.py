"""Desktop UI authorization and privacy regressions (synthetic data only)."""
import json,os,tempfile,time,unittest
from pathlib import Path
from unittest.mock import patch
from extras.desktop_closeout import DesktopController

class DesktopUIFixTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get("PLAINVAULT_TEST_ROOT",str(Path.cwd().parent)))
        self.base=Path(self.temp.name)
        self.work=self.base/"isolated";self.work.mkdir()
        self.other=self.base/"other-work";self.other.mkdir()
        self.source=self.base/"sessions";self.source.mkdir()
        self.tid="12345678-1234-1234-1234-123456789abc"
        p=self.source/"2026"/"12"/"26"/f"rollout-2026-12-26T00-00-00-{self.tid}.jsonl"
        p.parent.mkdir(parents=True)
        rows=[{"type":"session_meta","payload":{"id":self.tid}},{"type":"event_msg","payload":{"type":"user_message","message":"长期喜欢中文"}},{"type":"event_msg","payload":{"type":"user_message","message":"收工"}}]
        p.write_text("\n".join(json.dumps(x,ensure_ascii=False) for x in rows)+"\n",encoding="utf-8")
    def tearDown(self): self.temp.cleanup()
    def test_first_run_no_implicit_anchor(self):
        c=DesktopController(self.work); item=c.refresh({"codex":self.source})[0]
        plan=c.plan_screen([item])
        self.assertEqual(plan[0]["kind"],"initial")
        self.assertEqual(plan[0]["anchors"],[])
        with self.assertRaises(ValueError): c.screen([item])
        self.assertFalse(c.db.exists())
        result=c.screen([item],initial_choices={("codex",self.tid):"START"})
        self.assertEqual(result[0].added,1)
    def test_switch_workspace_closes_stale_review_window(self):
        import tkinter as tk
        from extras.desktop_closeout import launch
        try: root=tk.Tk();root.withdraw()
        except tk.TclError: self.skipTest("GUI unavailable")
        def widgets(w):
            for p in w.winfo_children():
                yield p
                yield from widgets(p)
        def button(w,caption):
            return next(x for x in widgets(w) if "text" in x.keys() and x.cget("text")==caption and hasattr(x,"invoke"))
        try:
            with patch("tkinter.Tk",return_value=root),patch.object(root,"mainloop",return_value=None),patch("tkinter.filedialog.askdirectory",side_effect=[str(self.work),str(self.other)]),patch("tkinter.messagebox.showwarning",side_effect=AssertionError("unexpected warning")):
                launch()
                choose=[w for w in widgets(root) if "text" in w.keys() and w.cget("text")=="选择" and hasattr(w,"invoke")][0]
                choose.invoke();button(root,"审核待确认").invoke()
                win=next(w for w in root.winfo_children() if isinstance(w,tk.Toplevel))
                self.assertTrue(win.winfo_exists())
                choose.invoke();root.update()
                self.assertFalse(win.winfo_exists())
                self.assertFalse((self.work/"desktop-review.sqlite").exists())
        finally: root.destroy()
    def test_only_explicit_old_db_selection_preserves_old_path(self):
        from closeout.store import process_incremental
        db=self.work/"review.sqlite"
        process_incremental(db,"codex",self.tid,[("a","长期喜欢中文")],lambda xs:["待核"],allowed_root=self.work,smart_resume=False)
        c=DesktopController(self.work,db_path=db)
        self.assertEqual(c.db,db)
        self.assertFalse((self.work/"desktop-review.sqlite").exists())
        self.assertEqual(len(c.pending()),1)
    def test_old_bookmark_requires_recovery_plan_and_explicit_token(self):
        from closeout.store import process_incremental,pending,get_bookmark
        db=self.work/"review.sqlite"
        process_incremental(db,"codex",self.tid,[("msg:2","长期喜欢中文")],lambda xs:["待核"],allowed_root=self.work,smart_resume=False)
        c=DesktopController(self.work,db_path=db)
        item=c.refresh({"codex":self.source})[0]
        before=get_bookmark(db,"codex",self.tid,allowed_root=self.work)
        plan=c.plan_screen([item])[0]
        self.assertEqual(plan["kind"],"recovery")
        self.assertTrue(plan["recovery_token"])
        self.assertEqual(get_bookmark(db,"codex",self.tid,allowed_root=self.work),before)
        with self.assertRaises(ValueError): c.screen([item])
        self.assertEqual(get_bookmark(db,"codex",self.tid,allowed_root=self.work),before)
        c.screen([item],recovery_tokens={("codex",self.tid):plan["recovery_token"]})
        self.assertEqual(len(pending(db,allowed_root=self.work)),1)
    def test_initial_gui_decline_scope_never_starts_screen(self):
        import tkinter as tk
        from extras.desktop_closeout import launch
        try: root=tk.Tk();root.withdraw()
        except tk.TclError: self.skipTest("GUI unavailable")
        def widgets(w):
            for p in w.winfo_children():
                yield p
                yield from widgets(p)
        def btn(caption):
            return next(x for x in widgets(root) if "text" in x.keys() and x.cget("text")==caption and hasattr(x,"invoke"))
        try:
            with patch("tkinter.Tk",return_value=root),patch.object(root,"mainloop",return_value=None),patch("tkinter.filedialog.askdirectory",side_effect=[str(self.work),str(self.source)]),patch("tkinter.messagebox.askyesno",side_effect=[True,False]) as consent,patch("tkinter.messagebox.showwarning",side_effect=AssertionError("unexpected warning")),patch.object(DesktopController,"screen",side_effect=AssertionError("screen called without first-range consent")) as screen:
                launch()
                choose=[w for w in widgets(root) if "text" in w.keys() and w.cget("text")=="选择" and hasattr(w,"invoke")]
                choose[0].invoke();choose[1].invoke();btn("刷新会话").invoke()
                next(w for w in widgets(root) if isinstance(w,tk.Listbox)).selection_set(0)
                btn("开始筛选").invoke()
                deadline=time.monotonic()+8
                while consent.call_count<2 and time.monotonic()<deadline:
                    root.update();time.sleep(.02)
                self.assertEqual(consent.call_count,2)
                self.assertFalse(screen.called)
                self.assertFalse((self.work/"desktop-review.sqlite").exists())
        finally: root.destroy()

    def test_gui_needs_source_reopened_and_approved_with_new_ticket(self):
        import tkinter as tk
        from extras.desktop_closeout import launch
        from closeout.store import process_incremental,pending
        from extras.desktop_review import inspect_review_row,decide_batch
        db=self.work/"desktop-review.sqlite"
        process_incremental(db,"codex",self.tid,[("msg:2","长期喜欢中文")],lambda xs:["待核"],allowed_root=self.work,smart_resume=False)
        fp=pending(db,allowed_root=self.work)[0]["fingerprint"]
        _,ticket=inspect_review_row(self.work,db,fp)
        decide_batch(self.work,db,[(fp,"needs_source")],{fp:ticket})
        try: root=tk.Tk();root.withdraw()
        except tk.TclError: self.skipTest("GUI unavailable")
        def widgets(w):
            for p in w.winfo_children():
                yield p
                yield from widgets(p)
        def btn(parent,caption):
            return next(x for x in widgets(parent) if "text" in x.keys() and x.cget("text")==caption and hasattr(x,"invoke"))
        try:
            with patch("tkinter.Tk",return_value=root),patch.object(root,"mainloop",return_value=None),patch("tkinter.filedialog.askdirectory",return_value=str(self.work)),patch("tkinter.messagebox.askyesno",return_value=True),patch("tkinter.messagebox.showwarning",side_effect=AssertionError("unexpected warning")):
                launch();btn(root,"选择").invoke();btn(root,"审核待确认").invoke()
                win=next(w for w in root.winfo_children() if isinstance(w,tk.Toplevel))
                lst=next(w for w in widgets(win) if isinstance(w,tk.Listbox))
                self.assertEqual(lst.size(),1)
                lst.selection_set(0);btn(win,"查看原话").invoke();btn(win,"重开待复核").invoke()
                lst.selection_set(0);btn(win,"查看原话").invoke();btn(win,"待写入候选").invoke();btn(win,"完成本批审核").invoke()
                btn(root,"导出本批").invoke();self.assertEqual(len(list((self.work/"exports").glob("*.json"))),1)
        finally: root.destroy()
    def test_confirmed_plan_digest_rejects_same_size_content_rewrite(self):
        c=DesktopController(self.work); item=c.refresh({"codex":self.source})[0]
        plan=c.plan_screen([item])[0]
        st=item.path.stat()
        raw=item.path.read_bytes().replace("长期喜欢中文".encode("utf-8"),"长期喜欢英文".encode("utf-8"))
        # Ensure byte length and filesystem timestamps remain unchanged.
        self.assertEqual(len(raw),st.st_size)
        item.path.write_bytes(raw);os.utime(item.path,ns=(st.st_atime_ns,st.st_mtime_ns))
        self.assertEqual(item.path.stat().st_ino,st.st_ino)
        with self.assertRaisesRegex(ValueError,"SOURCE_CHANGED_REFRESH"):
            c.screen([item],initial_choices={("codex",self.tid):"START"},expected_snapshots={("codex",self.tid):plan["snapshot_sha256"]})
        self.assertFalse(c.db.exists())
    def test_observation_window_displays_locations_not_candidate_text(self):
        from closeout.store import process_incremental
        import tkinter as tk
        from extras.desktop_closeout import launch
        db=self.work/"desktop-review.sqlite"
        for provider,thread in (("codex","first-session"),("agy","other-session")):
            process_incremental(db,provider,thread,[("msg:1","长期喜欢中文")],lambda xs:["待核"],allowed_root=self.work,desktop_mode=True,initial_anchor="START")
        try: root=tk.Tk();root.withdraw()
        except tk.TclError: self.skipTest("GUI unavailable")
        def widgets(w):
            for p in w.winfo_children():
                yield p
                yield from widgets(p)
        def btn(parent,caption):
            return next(x for x in widgets(parent) if "text" in x.keys() and x.cget("text")==caption and hasattr(x,"invoke"))
        try:
            with patch("tkinter.Tk",return_value=root),patch.object(root,"mainloop",return_value=None),patch("tkinter.filedialog.askdirectory",return_value=str(self.work)),patch("tkinter.messagebox.showwarning",side_effect=AssertionError("unexpected warning")):
                launch();btn(root,"选择").invoke();btn(root,"来源观察").invoke()
                win=next(w for w in root.winfo_children() if isinstance(w,tk.Toplevel))
                lst=next(w for w in widgets(win) if isinstance(w,tk.Listbox))
                self.assertEqual(lst.size(),2)
                entries="\n".join(str(x) for x in lst.get(0,"end"))
                self.assertIn("codex",entries);self.assertIn("agy",entries)
                self.assertNotIn("长期喜欢中文",entries)
        finally: root.destroy()
    def test_long_opaque_source_id_rejected_before_desktop_storage(self):
        source=self.base/"dsh"/"sessions";source.mkdir(parents=True)
        thread="session-"+("X"*40)
        p=source/"workspace"/thread/"session.v4.jsonl";p.parent.mkdir(parents=True)
        rows=[{"type":"session","id":thread},{"type":"user/message","seq":1,"data":{"source":{"kind":"user"},"content":[{"type":"text","text":"长期喜欢中文"}]}}]
        p.write_text("\n".join(json.dumps(x,ensure_ascii=False) for x in rows)+"\n",encoding="utf-8")
        c=DesktopController(self.work);item=c.refresh({"dsh":source})[0]
        with self.assertRaisesRegex(ValueError,"SOURCE_IDENTITY_NOT_SAFE"): c.plan_screen([item])
        with self.assertRaisesRegex(ValueError,"SOURCE_IDENTITY_NOT_SAFE"):
            c.screen([item],initial_choices={("dsh",thread):"START"})
        self.assertFalse(c.db.exists())