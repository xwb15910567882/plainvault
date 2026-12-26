"""Optional desktop review: pointer-only exclusions, checked recovery and atomic batch decisions."""
from __future__ import annotations
from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import stat
import sqlite3
from closeout.boundaries import ensure_safe_db_path, validate_allowed_root
from closeout.privacy import is_safe_for_screening, PREVIEW_SECRET_RE
from closeout.store import _fp, _open, _input, SOURCE, PROVIDERS

def desktop_safe(text):
    # Additional high-risk token patterns for raw desktop histories; never a claim
    # of automatic sensitivity classification.
    return is_safe_for_screening(text) and not PREVIEW_SECRET_RE.search(text)

def isolated_work_root(root, sources=()):
    raw=Path(root)
    if not raw.is_absolute(): raise ValueError("EXPLICIT_ISOLATED_ROOT_REQUIRED")
    for p in (*reversed(raw.parents),raw):
        s=p.lstat()
        if stat.S_ISLNK(s.st_mode) or getattr(s,"st_file_attributes",0)&getattr(stat,"FILE_ATTRIBUTE_REPARSE_POINT",0x400):
            raise ValueError("UNSAFE_WORK_ROOT")
    r=validate_allowed_root(raw)
    for source in sources:
        s=Path(source).resolve(strict=True)
        if r.is_relative_to(s) or s.is_relative_to(r): raise ValueError("WORK_ROOT_OVERLAPS_SOURCE")
    for p in (r,*r.parents):
        if any((p/x).exists() for x in (".git","AGENTS.md","AI-POLICY.md",".obsidian","01-Profile-个人档案","02-Projects-项目","USER.md")):
            raise ValueError("WORK_ROOT_MUST_BE_OUTSIDE_VAULT_AND_REPO")
    return r

def _db(root,db,must_exist=True):
    r=isolated_work_root(root)
    raw=Path(db)
    p=ensure_safe_db_path(r,raw,must_exist=must_exist)
    if p.exists():
        s=p.lstat()
        if not stat.S_ISREG(s.st_mode) or s.st_nlink!=1: raise ValueError("UNSAFE_DB")
    for side in (str(p)+"-wal",str(p)+"-shm",str(p)+"-journal"):
        sp=Path(side)
        if os.path.lexists(sp):
            s=sp.lstat()
            if not stat.S_ISREG(s.st_mode) or s.st_nlink!=1 or getattr(s,"st_file_attributes",0)&getattr(stat,"FILE_ATTRIBUTE_REPARSE_POINT",0x400): raise ValueError("UNSAFE_DB_SIDEFILE")
    if p.exists():
        allowed={"bookmark","candidate","receipt","review_decision","desktop_excluded"}
        try:
            with closing(sqlite3.connect(p.as_uri()+"?mode=ro",uri=True)) as cx:
                rows=cx.execute("SELECT type,name,tbl_name FROM sqlite_master").fetchall()
                if any(not (kind=="table" and name in allowed or kind=="index" and name.startswith("sqlite_autoindex_") and table in allowed) for kind,name,table in rows):
                    raise ValueError("UNEXPECTED_DB_SCHEMA")
        except sqlite3.DatabaseError:
            raise ValueError("UNEXPECTED_DB_SCHEMA") from None
    return p

def list_excluded(root,db):
    p=_db(root,db,False)
    if not p.exists(): return []
    with closing(sqlite3.connect(p.as_uri()+"?mode=ro",uri=True)) as cx:
        cx.row_factory=sqlite3.Row
        if cx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='desktop_excluded'").fetchone() is None: return []
        return [dict(r) for r in cx.execute("SELECT provider,thread,message_id,fingerprint,reason,state FROM desktop_excluded WHERE state='pending' ORDER BY rowid LIMIT 1000")]

def _key(pointer):
    try: k=tuple(pointer[x] for x in ("provider","thread","message_id","fingerprint"))
    except (KeyError,TypeError): raise ValueError("INVALID_POINTER") from None
    if k[0] not in PROVIDERS or any(not isinstance(x,str) or not SOURCE.fullmatch(x) for x in k[1:3]) or not isinstance(k[3],str) or len(k[3])!=64 or any(x not in "0123456789abcdef" for x in k[3]): raise ValueError("INVALID_POINTER")
    return k

def inspect_excluded(pointer,rows):
    """Retrieve a single exact original in memory from a reauthorized source."""
    k=_key(pointer); rows=_input(rows)
    match=[t for mid,t in rows if mid==k[2] and _fp(t)==k[3]]
    if len(match)!=1: raise ValueError("EXCLUDED_ORIGINAL_CHANGED_OR_MISSING")
    return match[0]

def resolve_excluded(root,db,pointer,rows,*,recover):
    if type(recover) is not bool: raise ValueError("EXPLICIT_REVIEW_REQUIRED")
    p=_db(root,db); k=_key(pointer); text=inspect_excluded(pointer,rows)
    with closing(_open(p,allowed_root=root)) as cx,cx:
        row=cx.execute("SELECT reason,state FROM desktop_excluded WHERE provider=? AND thread=? AND message_id=? AND fingerprint=?",k).fetchone()
        if row is None or row["state"]!="pending": raise ValueError("EXCLUDED_ALREADY_RESOLVED_OR_MISSING")
        if recover:
            if row["reason"]!="selector" or not desktop_safe(text): raise ValueError("PRIVACY_OR_LENGTH_BLOCK_CANNOT_EXPORT")
            cx.execute("INSERT OR IGNORE INTO candidate VALUES(?,?,?,?,?,?)",(k[3],k[0],k[1],k[2],text,"待核"))
        cx.execute("UPDATE desktop_excluded SET state=? WHERE provider=? AND thread=? AND message_id=? AND fingerprint=?",("recovered" if recover else "dismissed",*k))

def decide_batch(root,db,decisions,inspected):
    """Only explicitly inspected pending rows; all-or-nothing, no unselected dismissal."""
    if not isinstance(decisions,list) or not 1<=len(decisions)<=100 or not isinstance(inspected,set): raise ValueError("INVALID_BATCH")
    if any(not isinstance(d,tuple) or len(d)!=2 or d[0] not in inspected or d[1] not in ("approved","rejected","needs_source") for d in decisions): raise ValueError("REVIEW_EACH_ORIGINAL_FIRST")
    if len({x[0] for x in decisions})!=len(decisions): raise ValueError("DUPLICATE_DECISION")
    p=_db(root,db); stamp=datetime.now(timezone.utc).isoformat()
    with closing(_open(p,allowed_root=root)) as cx,cx:
        for fp,decision in decisions:
            row=cx.execute("SELECT c.text FROM candidate c LEFT JOIN review_decision d ON c.fingerprint=d.fingerprint WHERE c.fingerprint=? AND d.fingerprint IS NULL",(fp,)).fetchone()
            if row is None or _fp(row["text"])!=fp or (decision=="approved" and not desktop_safe(row["text"])): raise ValueError("STALE_OR_UNSAFE_CANDIDATE")
            cx.execute("INSERT INTO review_decision(fingerprint,decision,note,decided_at,exported) VALUES(?,?,?,?,0)",(fp,decision,"desktop human review",stamp))
def export_desktop_batch(root,db):
    """Export only new approved items, capped at five, without overwriting existing exports."""
    import json, hashlib
    from closeout.boundaries import ensure_within_root
    from closeout.review import render_reviewed_markdown, validate_candidate_record, _atomic_write_no_overwrite
    p=_db(root,db)
    out=ensure_within_root(root,"exports",must_exist=False,allow_dir=True)
    out.mkdir(exist_ok=True)
    out=ensure_within_root(root,out,must_exist=True,allow_dir=True)
    with closing(_open(p,allowed_root=root)) as cx,cx:
        items=[dict(x) for x in cx.execute("SELECT c.*,d.note,d.decided_at FROM candidate c JOIN review_decision d ON c.fingerprint=d.fingerprint WHERE d.decision='approved' AND d.exported=0 ORDER BY c.rowid LIMIT 5")]
        if not items: raise ValueError("NO_NEW_APPROVED_CANDIDATES")
        manifest=[]
        records=[]
        for item in items:
            fp=item["fingerprint"]; text=item["text"]; provider=item["provider"]; thread=item["thread"]; mid=item["message_id"]
            if _fp(text)!=fp or not desktop_safe(text) or provider not in PROVIDERS or not SOURCE.fullmatch(thread) or not SOURCE.fullmatch(mid):
                raise ValueError("UNSAFE_EXPORT_CANDIDATE")
            manifest.append([provider,thread,mid,fp])
            rec={"id":"cand-"+fp[:16],"created_at":item["decided_at"],"type":"preference","content":text,
                 "source":{"path":f"offline://{provider}/{thread}#{mid}","quote":text,"sha256":fp,"capture_id":f"{provider}:{thread}:{mid}"},
                 "assertion":"user_explicit","verification":"confirmed","sensitivity":"internal","status":"approved",
                 "proposed_target":None,"review_due":None,"decision":"desktop human review"}
            validate_candidate_record(rec); records.append(rec)
        digest=hashlib.sha256(json.dumps(manifest,separators=(",",":"),ensure_ascii=False).encode("utf-8")).hexdigest()
        md=render_reviewed_markdown(items,digest)
        data=(json.dumps({"scope":"offline_human_reviewed_only","vault_written":False,"source_sha256":digest,"source_kind":"candidate_manifest","candidates":records},indent=2,ensure_ascii=False)+"\n").encode("utf-8")
        tag=hashlib.sha256(md).hexdigest()[:24]
        for ext in (".md",".json"):
            target=out/f"reviewed-{tag}{ext}"
            if os.path.lexists(target):
                st=target.lstat()
                if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or getattr(st,"st_file_attributes",0)&getattr(stat,"FILE_ATTRIBUTE_REPARSE_POINT",0x400): raise ValueError("UNSAFE_EXPORT_TARGET")
        md_path,_=_atomic_write_no_overwrite(out,f"reviewed-{tag}.md",md)
        json_path,_=_atomic_write_no_overwrite(out,f"reviewed-{tag}.json",data)
        for item in items:
            cx.execute("UPDATE review_decision SET exported=1 WHERE fingerprint=? AND decision='approved' AND exported=0",(item["fingerprint"],))
        return {"markdown_path":str(md_path),"json_path":str(json_path),"exported_count":len(items),"vault_written":False}