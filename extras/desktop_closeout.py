"""Optional explicit three-client daily desktop organizer; no default discovery."""
from __future__ import annotations
from pathlib import Path
import re
from closeout.store import process_incremental, pending
from closeout.privacy import SENSITIVE, PREVIEW_SECRET_RE, preview_snippet
from closeout.routing import FullscopeSelector
from .desktop_sources import discover, read_selected
from .desktop_review import isolated_work_root, _db, list_excluded, inspect_excluded, resolve_excluded, decide_batch, export_desktop_batch, desktop_safe

class DesktopController:
    """Headless controller. No source reads until a selected screen/spot check."""
    def __init__(self,work_root):
        self.root=isolated_work_root(work_root)
        self.db=self.root/"desktop-review.sqlite"
        if any(p.name not in ("desktop-review.sqlite","desktop-review.sqlite-wal","desktop-review.sqlite-shm","desktop-review.sqlite-journal","exports") for p in self.root.iterdir()): raise ValueError("CHOOSE_DEDICATED_WORK_DIRECTORY")
        self.roots={}; self.sessions=[]
        _db(self.root,self.db,False)
    def refresh(self,roots,days=1):
        self.sessions=[]; self.roots={}
        if not isinstance(roots,dict) or not roots: raise ValueError("SELECT_SOURCE_ROOT")
        isolated_work_root(self.root,roots.values())
        fresh=[]
        for provider,root in roots.items(): fresh.extend(discover(provider,root,days))
        self.roots=dict(roots); self.sessions=sorted(fresh,key=lambda x:x.mtime_ns,reverse=True)
        return list(self.sessions)
    def screen(self,selected,*,node_path=None,selector=None,keyword="",smart_resume=True):
        if not isinstance(selected,list) or not 1<=len(selected)<=50 or len(set(selected))!=len(selected) or any(x not in self.sessions for x in selected): raise ValueError("EXPLICIT_SESSION_SELECTION_REQUIRED")
        isolated_work_root(self.root,self.roots.values()); _db(self.root,self.db,False)
        if selector is None:
            selector=lambda texts:["待核" if not keyword or keyword.casefold() in t.casefold() else None for t in texts]
        results=[]
        for info in selected:
            rows=read_selected(info,self.roots[info.provider],node_path=node_path)
            results.append(process_incremental(self.db,info.provider,info.thread,rows,selector,smart_resume=smart_resume,allowed_root=self.root,capture_excluded=True,precheck=desktop_safe))
        return results
    def preview(self,info,*,node_path=None):
        if info not in self.sessions: raise ValueError("EXPLICIT_SELECTION_REQUIRED")
        rows=read_selected(info,self.roots[info.provider],node_path=node_path)
        for _,text in rows:
            if text.strip() in ("收工","结束工作","收工整理个人信息"): continue
            if desktop_safe(text): return preview_snippet(text,80)
        return "未找到可安全显示的用户原话"
    def pending(self):
        _db(self.root,self.db,False)
        return pending(self.db,allowed_root=self.root) if self.db.exists() else []
    def exclusions(self): return list_excluded(self.root,self.db)
    def inspected_pointer(self,pointer,*,node_path=None):
        infos=[i for i in self.sessions if i.provider==pointer["provider"] and i.thread==pointer["thread"]]
        if len(infos)!=1:
            root=self.roots.get(pointer["provider"])
            if root is None: raise ValueError("REAUTHORIZE_AND_REFRESH_ORIGINAL_SESSION")
            # An explicitly selected exclusion may be older than the discovery window.
            infos=discover(pointer["provider"],root,target_thread=pointer["thread"])
        if len(infos)!=1: raise ValueError("REAUTHORIZE_AND_REFRESH_ORIGINAL_SESSION")
        rows=read_selected(infos[0],self.roots[infos[0].provider],node_path=node_path)
        return inspect_excluded(pointer,rows),rows

def launch():
    import tkinter as tk
    import threading, queue
    from tkinter import ttk, filedialog, messagebox
    app=tk.Tk(); app.title("本心库｜三端收工整理（可选扩展）"); app.geometry("960x760")
    app.option_add("*Font",("TkDefaultFont",13))
    ttk.Style(app).configure(".",font=("TkDefaultFont",13))
    busy=False; controller=None; sessions=[]; source_vars={p:tk.StringVar() for p in ("codex","agy","dsh")}
    work=tk.StringVar(); node=tk.StringVar(); days=tk.IntVar(value=1); smart=tk.BooleanVar(value=True)
    keyword=tk.StringVar(); endpoint=tk.StringVar(); model=tk.StringVar(); status=tk.StringVar(value="先选择独立工作目录和会话目录。不默认扫描。")
    form=ttk.Frame(app,padding=8); form.pack(fill="x")
    for row,(name,var) in enumerate([("隔离工作目录",work),("Codex sessions",source_vars["codex"]),("反重力 brain",source_vars["agy"]),("DSH sessions",source_vars["dsh"]),("Node（仅DSH压缩文件）",node)]):
        ttk.Label(form,text=name).grid(row=row,column=0,sticky="w")
        ttk.Entry(form,textvariable=var,width=66,state="readonly").grid(row=row,column=1,sticky="ew")
        def choose(v=var,is_file=(var is node)):
            if busy: return
            got=filedialog.askopenfilename(title="选取已安装 Node 可执行文件") if is_file else filedialog.askdirectory(title="明确选择目录")
            if got:
                v.set(got); box.delete(0,"end"); status.set("目录已更改，请刷新；之前的选择已取消。")
                nonlocal_reset()
        ttk.Button(form,text="选择",command=choose).grid(row=row,column=2)
    form.columnconfigure(1,weight=1)
    controls=ttk.Frame(app,padding=8); controls.pack(fill="x")
    ttk.Label(controls,text="会话时间：").pack(side="left")
    for d,label in ((1,"今天"),(3,"近3天"),(7,"近7天")): ttk.Radiobutton(controls,text=label,variable=days,value=d).pack(side="left")
    ttk.Checkbutton(controls,text="从上次收工处续筛",variable=smart).pack(side="left")
    ttk.Label(controls,text="离线关键词（可空）：").pack(side="left")
    ttk.Entry(controls,textvariable=keyword,width=15).pack(side="left")
    llm=ttk.Frame(app,padding=8); llm.pack(fill="x")
    ttk.Label(llm,text="可选本机模型（留空=离线）：回环地址").pack(side="left")
    ttk.Entry(llm,textvariable=endpoint,width=25).pack(side="left")
    ttk.Label(llm,text="模型名").pack(side="left")
    ttk.Entry(llm,textvariable=model,width=20).pack(side="left")
    box=tk.Listbox(app,selectmode="extended",exportselection=False,height=12); box.pack(fill="both",expand=True,padx=10,pady=4)
    ttk.Label(app,textvariable=status,wraplength=900).pack(fill="x",padx=10)
    buttons=ttk.Frame(app,padding=8); buttons.pack(fill="x")
    def nonlocal_reset():
        nonlocal controller,sessions
        controller=None; sessions=[]
    def set_busy(value):
        nonlocal busy
        busy=value
        for parent in (form,controls,llm,buttons):
            for child in parent.winfo_children():
                if isinstance(child,(ttk.Button,ttk.Radiobutton,ttk.Checkbutton)):
                    child.state(["disabled"] if value else ["!disabled"])
        box.configure(state="disabled" if value else "normal")
    def report_error(exc):
        code=str(exc); code=code if re.fullmatch(r"[A-Z0-9_]{1,80}",code) else type(exc).__name__
        status.set("操作停止："+code+"。已完成的会话检查点保留；刷新、核对目录与格式后再试。")
        messagebox.showwarning("操作未完成",status.get())
    def safe_call(fn):
        if busy: return
        try: fn()
        except Exception as exc:
            report_error(exc)
    def refresh():
        nonlocal controller,sessions
        box.delete(0,"end"); sessions=[]; controller=None
        if not work.get(): raise ValueError("SELECT_WORK_ROOT")
        controller=DesktopController(Path(work.get()))
        roots={p:Path(v.get()) for p,v in source_vars.items() if v.get()}
        sessions=controller.refresh(roots,days.get())
        for info in sessions: box.insert("end",info.label)
        status.set(f"找到 {len(sessions)} 个会话（只列元数据，未读正文）。请逐个选择。")
    def current():
        nonlocal controller
        if not work.get(): raise ValueError("SELECT_WORK_ROOT")
        if controller is None: controller=DesktopController(Path(work.get()))
        return controller
    def preview():
        c=current(); ids=box.curselection()
        if len(ids)!=1: raise ValueError("SELECT_ONE_SESSION_FOR_PREVIEW")
        if not messagebox.askyesno("预览选中会话","只读这个会话并在本机显示通过隐私门的短片段，不保存、不发模型。继续？"): return
        messagebox.showinfo("原话短预览",c.preview(sessions[ids[0]],node_path=Path(node.get()) if node.get() else None))
    def screen():
        c=current(); indices=box.curselection()
        if not indices or len(indices)>50: raise ValueError("EXPLICIT_SELECTION_REQUIRED")
        if not messagebox.askyesno("确认读取","只读所选会话并筛选；仅在隔离工作目录保存候选、指纹与书签。继续？"): return
        selector=None
        if endpoint.get() or model.get():
            if not endpoint.get() or not model.get(): raise ValueError("BOTH_MODEL_FIELDS_REQUIRED")
            if not messagebox.askyesno("本机模型","仅通过隐私门的原话送往你指定的本机回环模型。继续？"): return
            from .local_llm import LoopbackOpenAISender
            selector=FullscopeSelector(LoopbackOpenAISender(endpoint.get(),model.get()))
        chosen=[sessions[i] for i in indices]
        opts={"node_path":Path(node.get()) if node.get() else None,"selector":selector,"keyword":keyword.get(),"smart_resume":smart.get()}
        done=queue.SimpleQueue()
        def worker():
            try: done.put((True,c.screen(chosen,**opts)))
            except Exception as exc: done.put((False,exc))
        def poll():
            try: ok,result=done.get_nowait()
            except queue.Empty: app.after(100,poll); return
            set_busy(False)
            if not ok: report_error(result); return
            status.set(f"筛选完成：{len(result)} 个会话，新增候选 {sum(x.added for x in result)}，隐私/长度拦截 {sum(x.blocked for x in result)}。")
            if sum(x.added for x in result)>0: safe_call(review)
        set_busy(True); status.set("正在筛选明确选中的会话，请稍候；界面保持响应。")
        threading.Thread(target=worker,daemon=False).start()
        app.after(100,poll)
    def review():
        c=current(); rows=c.pending(); inspected=set(); decisions={}
        win=tk.Toplevel(app); win.title("候选原话：逐条核对，再批量提交"); win.geometry("820x580")
        lst=tk.Listbox(win,exportselection=False,height=9); lst.pack(fill="x",padx=6,pady=6)
        body=tk.Text(win,height=12,wrap="word",font=("TkDefaultFont",14)); body.pack(fill="both",expand=True,padx=6)
        def redraw():
            lst.delete(0,"end")
            for row in rows: lst.insert("end",f"{row['provider']} {row['thread'][:12]} / {row['message_id']}  {decisions.get(row['fingerprint'],'未决定')}")
        redraw()
        def item():
            i=lst.curselection()
            if not i: raise ValueError("SELECT_REVIEW_ITEM")
            return rows[i[0]]
        def inspect():
            row=item()
            from closeout.store import _fp
            if _fp(row["text"])!=row["fingerprint"]: raise ValueError("STALE_OR_TAMPERED_CANDIDATE")
            body.delete("1.0","end"); body.insert("end",row["text"]); inspected.add(row["fingerprint"])
        def mark(d):
            row=item(); fp=row["fingerprint"]
            if fp not in inspected: raise ValueError("INSPECT_FIRST")
            decisions[fp]=d; redraw(); body.delete("1.0","end")
        def commit():
            if not decisions: raise ValueError("NO_DECISIONS")
            if not messagebox.askyesno("提交本批","只处理明确核对并选择决定的条目。其他仍待审核。提交？",parent=win): return
            decide_batch(c.root,c.db,list(decisions.items()),inspected); win.destroy(); status.set(f"已提交 {len(decisions)} 项人工决定；未写正式档案。")
        bar=ttk.Frame(win); bar.pack(fill="x")
        for name,fn in [("查看原话",inspect),("待写入候选",lambda:mark("approved")),("忽略",lambda:mark("rejected")),("待补来源",lambda:mark("needs_source")),("完成本批审核",commit)]:
            ttk.Button(bar,text=name,command=lambda f=fn:safe_call(f)).pack(side="left")
    def spot():
        c=current(); ptrs=c.exclusions()
        win=tk.Toplevel(app); win.title("抽查排除项（仅前1000条，处理后重新打开）"); win.geometry("820x530")
        lst=tk.Listbox(win,exportselection=False,height=9); lst.pack(fill="x")
        for p in ptrs: lst.insert("end",f"{p['provider']} {p['thread'][:12]} / {p['message_id']} [{p['reason']}]")
        txt=tk.Text(win,wrap="word",height=12); txt.pack(fill="both",expand=True)
        inspected=None
        def show():
            nonlocal inspected
            i=lst.curselection()
            if not i: raise ValueError("SELECT_EXCLUSION")
            p=ptrs[i[0]]; raw,rows=c.inspected_pointer(p,node_path=Path(node.get()) if node.get() else None)
            inspected=p
            txt.delete("1.0","end"); txt.insert("end","含可能的凭据或身份信息，原文不显示、不出件。" if SENSITIVE.search(raw) or PREVIEW_SECRET_RE.search(raw) else raw)
        def resolve(recover):
            if inspected is None: raise ValueError("INSPECT_FIRST")
            selected=lst.curselection()
            if not selected or ptrs[selected[0]]!=inspected: raise ValueError("INSPECT_CURRENT_FIRST")
            if not messagebox.askyesno("确认抽查","恢复到待审队列（仍需人工批准）？" if recover else "标记本项已抽查并忽略？",parent=win): return
            _,rows=c.inspected_pointer(inspected,node_path=Path(node.get()) if node.get() else None)
            resolve_excluded(c.root,c.db,inspected,rows,recover=recover); win.destroy(); status.set("抽查决定已保存。")
        bar=ttk.Frame(win); bar.pack()
        for name,fn in [("回读原话",show),("恢复安全漏筛项",lambda:resolve(True)),("确认忽略",lambda:resolve(False))]: ttk.Button(bar,text=name,command=lambda f=fn:safe_call(f)).pack(side="left")
    def export():
        c=current()
        if messagebox.askyesno("隔离出件","仅导出新批准候选（每次最多5项），不会写个人档案。继续？"):
            r=export_desktop_batch(c.root,c.db); status.set(f"已隔离出件 {r['exported_count']} 项；请到工作目录 exports 查看。")
    for name,fn in [("刷新会话",refresh),("预览所选",preview),("开始筛选",screen),("审核待确认",review),("抽查排除",spot),("导出本批",export)]: ttk.Button(buttons,text=name,command=lambda f=fn:safe_call(f)).pack(side="left",padx=4)
    def quit_window():
        if busy:
            messagebox.showwarning("筛选进行中","请等待当前已授权会话完成，避免中断检查点。")
        else: app.destroy()
    app.protocol("WM_DELETE_WINDOW",quit_window)
    app.mainloop()

def main():
    try: launch()
    except (ImportError,RuntimeError): print("GUI_UNAVAILABLE"); return 2
    except Exception as exc:
        if type(exc).__name__=="TclError": print("GUI_UNAVAILABLE"); return 2
        raise
    return 0

if __name__=="__main__": raise SystemExit(main())