"""Optional explicit three-client daily desktop organizer; no default discovery."""
from __future__ import annotations
from pathlib import Path
import re, hashlib, json
from closeout.store import process_incremental, get_bookmark, TRIGGERS, desktop_recovery_token, desktop_observations
from closeout.privacy import preview_snippet
from closeout.routing import FullscopeSelector
from .desktop_sources import discover, read_selected
from .desktop_review import isolated_work_root, _db, list_excluded, inspect_excluded, resolve_excluded, decide_batch, export_desktop_batch, desktop_safe, select_review_db, list_review_rows, inspect_review_row, reopen_review, _source_id, _source_safe

class DesktopController:
    """Headless controller. No source reads until a selected screen/spot check."""
    def __init__(self,work_root,*,db_path=None):
        self.root=isolated_work_root(work_root)
        self.db=select_review_db(self.root,selected=db_path)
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
    def _check_selection(self,selected):
        if not isinstance(selected,list) or not 1<=len(selected)<=50 or len(set(selected))!=len(selected) or any(x not in self.sessions for x in selected): raise ValueError("EXPLICIT_SESSION_SELECTION_REQUIRED")
        isolated_work_root(self.root,self.roots.values()); _db(self.root,self.db,False)
    def _read_rows(self,info,*,node_path=None):
        if not _source_id(info.thread,thread=True,provider=info.provider):
            raise ValueError("SOURCE_IDENTITY_NOT_SAFE")
        rows=read_selected(info,self.roots[info.provider],node_path=node_path)
        if any(not _source_safe(info.provider,info.thread,mid) for mid,_ in rows):
            raise ValueError("SOURCE_IDENTITY_NOT_SAFE")
        return rows
    @staticmethod
    def _snapshot_digest(rows):
        return hashlib.sha256(json.dumps(rows,ensure_ascii=False,separators=(",",":")).encode("utf-8")).hexdigest()
    def plan_screen(self,selected,*,node_path=None):
        """Read only explicitly selected snapshots, return bounded metadata, not raw content.
        The caller must subsequently choose first anchors/recovery and authorize screening.
        """
        self._check_selection(selected)
        plan=[]
        for info in selected:
            rows=self._read_rows(info,node_path=node_path)
            key=(info.provider,info.thread)
            bm=get_bookmark(self.db,*key,allowed_root=self.root)
            options=[{"id":mid,"prior_count":i+1} for i,(mid,text) in enumerate(rows) if i<len(rows)-1 and text.strip() in TRIGGERS]
            entry={"key":key,"label":info.label,"row_count":len(rows),"snapshot_sha256":self._snapshot_digest(rows),"kind":"resume","anchors":[],"recovery_token":None}
            if bm is None:
                entry.update(kind="initial" if rows else "empty",anchors=options)
            else:
                try: token=desktop_recovery_token(self.db,*key,rows,allowed_root=self.root)
                except ValueError as exc:
                    if str(exc)!="RECOVERY_NOT_NEEDED": raise
                else: entry.update(kind="recovery",recovery_token=token)
            plan.append(entry)
        return plan
    def screen(self,selected,*,node_path=None,selector=None,keyword="",smart_resume=True,initial_choices=None,recovery_tokens=None,expected_snapshots=None):
        self._check_selection(selected)
        initial_choices={} if initial_choices is None else initial_choices
        recovery_tokens={} if recovery_tokens is None else recovery_tokens
        chosen={(x.provider,x.thread) for x in selected}
        if not isinstance(initial_choices,dict) or not isinstance(recovery_tokens,dict) or not set(initial_choices)<=chosen or not set(recovery_tokens)<=chosen:
            raise ValueError("INVALID_SESSION_AUTHORIZATION")
        if expected_snapshots is not None and (not isinstance(expected_snapshots,dict) or set(expected_snapshots)!=chosen or any(not isinstance(x,str) or not re.fullmatch(r"[0-9a-f]{64}",x) for x in expected_snapshots.values())):
            raise ValueError("INVALID_SNAPSHOT_AUTHORIZATION")
        if selector is None:
            selector=lambda texts:["待核" if not keyword or keyword.casefold() in t.casefold() else None for t in texts]
        results=[]
        for info in selected:
            rows=self._read_rows(info,node_path=node_path)
            key=(info.provider,info.thread)
            if expected_snapshots is not None and self._snapshot_digest(rows)!=expected_snapshots[key]:
                raise ValueError("SOURCE_CHANGED_REFRESH")
            if rows and get_bookmark(self.db,*key,allowed_root=self.root) is None and key not in initial_choices:
                raise ValueError("INITIAL_ANCHOR_REQUIRED")
            results.append(process_incremental(self.db,*key,rows,selector,smart_resume=smart_resume,allowed_root=self.root,capture_excluded=True,precheck=desktop_safe,
                                               desktop_mode=True,initial_anchor=initial_choices.get(key),recovery_token=recovery_tokens.get(key)))
        return results
    def preview(self,info,*,node_path=None):
        if info not in self.sessions: raise ValueError("EXPLICIT_SELECTION_REQUIRED")
        rows=self._read_rows(info,node_path=node_path)
        for _,text in rows:
            if text.strip() in ("收工","结束工作","收工整理个人信息"): continue
            if desktop_safe(text): return preview_snippet(text,80)
        return "未找到可安全显示的用户原话"
    def pending(self):
        _db(self.root,self.db,False)
        return list_review_rows(self.root,self.db,include_reopenable=True) if self.db.exists() else []
    def observations(self):
        _db(self.root,self.db,False)
        return desktop_observations(self.db,allowed_root=self.root,limit=200)
    def exclusions(self): return list_excluded(self.root,self.db)
    def inspected_pointer(self,pointer,*,node_path=None):
        infos=[i for i in self.sessions if i.provider==pointer["provider"] and i.thread==pointer["thread"]]
        if len(infos)!=1:
            root=self.roots.get(pointer["provider"])
            if root is None: raise ValueError("REAUTHORIZE_AND_REFRESH_ORIGINAL_SESSION")
            # An explicitly selected exclusion may be older than the discovery window.
            infos=discover(pointer["provider"],root,target_thread=pointer["thread"])
        if len(infos)!=1: raise ValueError("REAUTHORIZE_AND_REFRESH_ORIGINAL_SESSION")
        rows=self._read_rows(infos[0],node_path=node_path)
        return inspect_excluded(pointer,rows,source_provider=infos[0].provider,source_thread=infos[0].thread),rows,infos[0].provider,infos[0].thread

def launch():
    import tkinter as tk
    import threading, queue
    from tkinter import ttk, filedialog, messagebox
    app=tk.Tk(); app.title("本心库｜三端收工整理（可选扩展）"); app.geometry("960x760")
    app.option_add("*Font",("TkDefaultFont",13))
    ttk.Style(app).configure(".",font=("TkDefaultFont",13))
    busy=False; controller=None; sessions=[]; source_vars={p:tk.StringVar() for p in ("codex","agy","dsh")}
    work=tk.StringVar(); node=tk.StringVar(); db_choice=tk.StringVar(); days=tk.IntVar(value=1); smart=tk.BooleanVar(value=False)
    keyword=tk.StringVar(); endpoint=tk.StringVar(); model=tk.StringVar(); status=tk.StringVar(value="先选择独立工作目录和会话目录。不默认扫描。")
    form=ttk.Frame(app,padding=8); form.pack(fill="x")
    for row,(name,var) in enumerate([("隔离工作目录",work),("Codex sessions",source_vars["codex"]),("反重力 brain",source_vars["agy"]),("DSH sessions",source_vars["dsh"]),("Node（仅DSH压缩文件）",node),("旧数据库（可选，原路径）",db_choice)]):
        ttk.Label(form,text=name).grid(row=row,column=0,sticky="w")
        ttk.Entry(form,textvariable=var,width=66,state="readonly").grid(row=row,column=1,sticky="ew")
        def choose(v=var,is_file=(var is node or var is db_choice)):
            if busy: return
            if v is node:
                if not messagebox.askyesno("可信 Node","只选择你本人可信的本机已安装 Node；该程序将接收明确选择的DSH压缩原始字节。勿选不明可执行文件。继续？"): return
                got=filedialog.askopenfilename(title="选择可信的已安装 Node")
            elif v is db_choice:
                got=filedialog.askopenfilename(title="选择同一工作目录内既有数据库",filetypes=[("SQLite","*.sqlite")])
            else: got=filedialog.askdirectory(title="明确选择目录")
            if got:
                if v is work: db_choice.set("")
                v.set(got); box.delete(0,"end"); status.set("目录已更改，请刷新；旧窗口和选择已取消。")
                nonlocal_reset()
        ttk.Button(form,text="选择",command=choose).grid(row=row,column=2)
    form.columnconfigure(1,weight=1)
    controls=ttk.Frame(app,padding=8); controls.pack(fill="x")
    ttk.Label(controls,text="会话时间：").pack(side="left")
    for d,label in ((1,"今天"),(3,"近3天"),(7,"近7天")): ttk.Radiobutton(controls,text=label,variable=days,value=d).pack(side="left")
    ttk.Checkbutton(controls,text="首次可选历史收工锚",variable=smart).pack(side="left")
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
    def close_subwindows():
        for child in app.winfo_children():
            if isinstance(child,tk.Toplevel): child.destroy()
    def nonlocal_reset():
        nonlocal controller,sessions
        close_subwindows()
        controller=None; sessions=[]
    def child_call(c,win,fn):
        if controller is not c or not win.winfo_exists(): return
        safe_call(fn)
    def set_busy(value):
        nonlocal busy
        busy=value
        for parent in (form,controls,llm,buttons):
            for child in parent.winfo_children():
                if isinstance(child,(ttk.Button,ttk.Radiobutton,ttk.Checkbutton,ttk.Entry)):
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
        box.delete(0,"end"); nonlocal_reset()
        if not work.get(): raise ValueError("SELECT_WORK_ROOT")
        controller=DesktopController(Path(work.get()),db_path=Path(db_choice.get()) if db_choice.get() else None)
        roots={p:Path(v.get()) for p,v in source_vars.items() if v.get()}
        sessions=controller.refresh(roots,days.get())
        for info in sessions: box.insert("end",info.label)
        status.set(f"找到 {len(sessions)} 个会话（只列元数据，未读正文）。请逐个选择。")
    def current():
        nonlocal controller
        if not work.get(): raise ValueError("SELECT_WORK_ROOT")
        if controller is None: controller=DesktopController(Path(work.get()),db_path=Path(db_choice.get()) if db_choice.get() else None)
        return controller
    def preview():
        c=current(); ids=box.curselection()
        if len(ids)!=1: raise ValueError("SELECT_ONE_SESSION_FOR_PREVIEW")
        if not messagebox.askyesno("预览选中会话","在本机读取选中会话的完整有界日志后，只显示通过隐私门的短用户原话，不保存、不发模型。继续？"): return
        messagebox.showinfo("原话短预览",c.preview(sessions[ids[0]],node_path=Path(node.get()) if node.get() else None))
    def screen():
        c=current(); indices=box.curselection()
        if not indices or len(indices)>50: raise ValueError("EXPLICIT_SELECTION_REQUIRED")
        if not messagebox.askyesno("确认读取","在本机读取所选会话的完整有界日志来核对原话和书签。只有你确认首次筛选范围或继续有效书签后才保存候选；默认不发送模型。继续读取核对？"): return
        close_subwindows()
        chosen=[sessions[i] for i in indices]
        chosen_node=Path(node.get()) if node.get() else None
        historical=smart.get(); requested_keyword=keyword.get()
        requested_endpoint=endpoint.get(); requested_model=model.get()
        if bool(requested_endpoint)!=bool(requested_model): raise ValueError("BOTH_MODEL_FIELDS_REQUIRED")
        plans=queue.SimpleQueue()
        def planner():
            try: plans.put((True,c.plan_screen(chosen,node_path=chosen_node)))
            except Exception as exc: plans.put((False,exc))
        def finish_plan():
            try: ok,plan=plans.get_nowait()
            except queue.Empty: app.after(100,poll_plan_safely); return
            set_busy(False)
            if not ok: report_error(plan); return
            if controller is not c: return
            choices={}; recoveries={}; heads=[]
            for info in plan:
                if info["kind"]=="initial":
                    anchors=info["anchors"]
                    if historical and anchors:
                        a=anchors[-1]
                        if messagebox.askyesno("明确确认历史收工锚",f"{info['label']}：找到非末条历史收工标记 {a['id']}（前 {a['prior_count']} 条将跳过）。只有此前已经整理过这些内容时才选是；否=另行确认从头。是否确认该历史锚？"):
                            choices[info["key"]]=a["id"]; continue
                    heads.append(info)
                elif info["kind"]=="recovery":
                    if not messagebox.askyesno("书签需要核验回补",f"{info['label']}：旧书签缺少前缀证明，或历史原话发生变化。是否明确允许重新核对当前选中完整会话（{info['row_count']} 条）？既有审核、候选、出件保留，不自动覆盖；否=取消本轮。"): return
                    recoveries[info["key"]]=info["recovery_token"]
            if heads:
                count=sum(p["row_count"] for p in heads)
                if not messagebox.askyesno("首次从头筛选",f"{len(heads)} 个首次会话尚无已核书签，共 {count} 条用户原话。是否明确批准从头筛选这些所选会话？否=取消本轮。"): return
                choices.update({p["key"]:"START" for p in heads})
            selector=None
            if requested_endpoint:
                if not messagebox.askyesno("本机模型确认","仅通过隐私预检的原话送到你指定的回环服务。预检可能漏过私密数据，回环服务也可能代理云端或保存日志；请确认由你控制、可信且不会外传，否则取消并留空使用离线模式。是否明确批准模型筛选？"): return
                from .local_llm import LoopbackOpenAISender
                selector=FullscopeSelector(LoopbackOpenAISender(requested_endpoint,requested_model))
            opts={"node_path":chosen_node,"selector":selector,"keyword":requested_keyword,"initial_choices":choices,"recovery_tokens":recoveries,"expected_snapshots":{p["key"]:p["snapshot_sha256"] for p in plan}}
            done=queue.SimpleQueue()
            def worker():
                try: done.put((True,c.screen(chosen,**opts)))
                except Exception as exc: done.put((False,exc))
            def poll():
                try: finished,result=done.get_nowait()
                except queue.Empty: app.after(100,poll);return
                set_busy(False)
                if not finished: report_error(result);return
                if controller is not c: return
                status.set(f"筛选完成：{len(result)} 个会话，新增候选 {sum(x.added for x in result)}，隐私/长度拦截 {sum(x.blocked for x in result)}。")
                if sum(x.added for x in result)>0: safe_call(review)
            set_busy(True); status.set("正在筛选明确授权的范围，请稍候。")
            threading.Thread(target=worker,daemon=False).start(); app.after(100,poll)
        def poll_plan_safely():
            try: finish_plan()
            except Exception as exc: set_busy(False); report_error(exc)
        set_busy(True); status.set("正在本机核对所选会话范围；尚未筛选或发模型。")
        threading.Thread(target=planner,daemon=False).start(); app.after(100,poll_plan_safely)
    def review():
        c=current(); rows=c.pending(); inspected={}; safe_review=set(); decisions={}
        win=tk.Toplevel(app); win.title("候选原话：逐条核对，再批量提交"); win.geometry("820x620")
        lst=tk.Listbox(win,exportselection=False,height=9); lst.pack(fill="x",padx=6,pady=6)
        body=tk.Text(win,height=12,wrap="word",font=("TkDefaultFont",14),state="disabled"); body.pack(fill="both",expand=True,padx=6)
        def show_text(value):
            body.configure(state="normal"); body.delete("1.0","end"); body.insert("end",value); body.configure(state="disabled")
        def redraw():
            lst.delete(0,"end")
            for row in rows: lst.insert("end",f"{row['provider']} {str(row['thread'])[:12]} / {row['message_id']}  {decisions.get(row['fingerprint'],row.get('review_state','pending'))}")
        redraw()
        def item():
            i=lst.curselection()
            if not i: raise ValueError("SELECT_REVIEW_ITEM")
            return rows[i[0]]
        def inspect():
            row=item(); fp=row["fingerprint"]
            record,ticket=inspect_review_row(c.root,c.db,fp,expected=row)
            inspected[fp]=ticket
            if not record.get("safe") or not desktop_safe(record.get("text","")):
                show_text("该候选未通过统一隐私与出处检查，原话隐藏，不能批准出件。只可明确忽略或待补来源。"); safe_review.discard(fp); decisions.pop(fp,None); return
            safe_review.add(fp)
            note=record.get("observation_notice") or row.get("observation_notice") or ""
            if not isinstance(note,str): note=""
            observations=desktop_observations(c.db,fingerprint=fp,allowed_root=c.root,limit=21)
            shown=[]
            for obs in observations[:20]:
                provider=str(obs.get("provider","")); thread=str(obs.get("thread","")); mid=str(obs.get("message_id","")); state=str(obs.get("state",""))
                if not _source_safe(provider,thread,mid): continue
                shown.append(f"{provider} {thread[:36]} / {mid}  {'待复核' if state=='revisit_required' else '已登记'}")
            suffix="\n\n其他来源定位（不自动改变决定）：\n"+"\n".join(shown) if shown else ""
            if len(observations)>20: suffix+="\n仅展示前20项定位。"
            show_text(record["text"]+("\n\n"+note if note else "")+suffix)
        def mark(d):
            row=item(); fp=row["fingerprint"]
            if fp not in inspected: raise ValueError("INSPECT_FIRST")
            if row.get("review_state","pending")!="pending": raise ValueError("REOPEN_BEFORE_REVIEW")
            decisions[fp]=d; redraw(); show_text("")
        def reopen():
            nonlocal rows
            row=item(); fp=row["fingerprint"]
            if fp not in inspected: raise ValueError("INSPECT_FIRST")
            if row.get("review_state") not in ("needs_source","legacy_unbound","revisit_rejected"): raise ValueError("NOT_REOPENABLE")
            if not messagebox.askyesno("明确重开旧决定","保留过去的审核记录，不自动批准；只将选中项重开为待审，之后必须重新核对原话和出处。继续？",parent=win): return
            reopen_review(c.root,c.db,inspected[fp]); inspected.pop(fp,None); safe_review.discard(fp); decisions.pop(fp,None)
            rows=c.pending(); redraw(); show_text("")
        def commit():
            if not decisions: raise ValueError("NO_DECISIONS")
            if not messagebox.askyesno("提交本批","只处理明确核对并选择决定的条目。其他仍待审核。提交？",parent=win): return
            decide_batch(c.root,c.db,list(decisions.items()),{fp:inspected[fp] for fp in decisions}); win.destroy(); status.set(f"已提交 {len(decisions)} 项人工决定；未写正式档案。")
        bar=ttk.Frame(win); bar.pack(fill="x")
        for name,fn in [("查看原话",inspect),("待写入候选",lambda:mark("approved")),("忽略",lambda:mark("rejected")),("待补来源",lambda:mark("needs_source")),("重开待复核",reopen),("完成本批审核",commit)]:
            ttk.Button(bar,text=name,command=lambda f=fn:child_call(c,win,f)).pack(side="left")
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
            p=ptrs[i[0]]; display,rows,provider,thread=c.inspected_pointer(p,node_path=Path(node.get()) if node.get() else None)
            inspected=p
            txt.delete("1.0","end"); txt.insert("end",display if p["reason"]=="selector" and desktop_safe(display) else "隐私或长度拦截、或再次检查未通过；原文隐藏，不可直接恢复出件。")
        def resolve(recover):
            if inspected is None: raise ValueError("INSPECT_FIRST")
            selected=lst.curselection()
            if not selected or ptrs[selected[0]]!=inspected: raise ValueError("INSPECT_CURRENT_FIRST")
            if not messagebox.askyesno("确认抽查","恢复到待审队列（仍需人工批准）？" if recover else "标记本项已抽查并忽略？",parent=win): return
            _,rows,provider,thread=c.inspected_pointer(inspected,node_path=Path(node.get()) if node.get() else None)
            resolve_excluded(c.root,c.db,inspected,rows,recover=recover,source_provider=provider,source_thread=thread); win.destroy(); status.set("抽查决定已保存。")
        bar=ttk.Frame(win); bar.pack()
        for name,fn in [("回读原话",show),("恢复安全漏筛项",lambda:resolve(True)),("确认忽略",lambda:resolve(False))]: ttk.Button(bar,text=name,command=lambda f=fn:child_call(c,win,f)).pack(side="left")
    def observations():
        c=current(); rows=c.observations()
        win=tk.Toplevel(app); win.title("来源观察｜最多200条（仅定位，不读原话）");win.geometry("820x520")
        lst=tk.Listbox(win,exportselection=False,height=20);lst.pack(fill="both",expand=True,padx=8,pady=8)
        ttk.Label(win,text="只读显示同文新来源与待复核状态。已有审核和出件不会自动改变。",wraplength=760).pack(fill="x")
        for obs in rows:
            provider=str(obs.get("provider","")); thread=str(obs.get("thread","")); mid=str(obs.get("message_id","")); state=str(obs.get("state",""))
            if not _source_safe(provider,thread,mid):
                lst.insert("end","来源定位不安全，已隐藏。"); continue
            lst.insert("end",f"{provider} {thread[:36]} / {mid}  {'待复核' if state=='revisit_required' else '已登记'}")
    def export():
        c=current()
        if messagebox.askyesno("隔离出件","仅导出新批准候选（每次最多5项），不会写个人档案。继续？"):
            r=export_desktop_batch(c.root,c.db); status.set(f"已隔离出件 {r['exported_count']} 项；请到工作目录 exports 查看。")
    for name,fn in [("刷新会话",refresh),("预览所选",preview),("开始筛选",screen),("审核待确认",review),("抽查排除",spot),("来源观察",observations),("导出本批",export)]: ttk.Button(buttons,text=name,command=lambda f=fn:safe_call(f)).pack(side="left",padx=4)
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