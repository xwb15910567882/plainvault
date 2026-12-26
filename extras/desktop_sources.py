"""Opt-in, bounded read-only discovery of explicitly selected desktop log roots.

No guessed home dirs, titles, accounts, credentials, background tasks or body
reads during discovery. The default closeout core retains its stricter paths.
"""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath
import os
import re
import stat
import subprocess

from closeout.readers import parse, parse_codex_rollout

LIMITS={"codex":64*1024*1024,"agy":16*1024*1024,"dsh":16*1024*1024}
ROOT_NAMES={"codex":"sessions","agy":"brain","dsh":"sessions"}
UUID=r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
ROLLOUT=re.compile(r"rollout-[0-9T:._-]+-("+UUID+r")\.jsonl\Z")
THREAD=re.compile(r"(?:session-)?"+UUID+r"\Z")
DSH_THREAD=re.compile(r"(?:session-[A-Za-z0-9_-]{8,120}|"+UUID+r")\Z")
YEAR=re.compile(r"20\d{2}\Z"); MONTH=re.compile(r"(?:0[1-9]|1[0-2])\Z")
DAY=re.compile(r"(?:0[1-9]|[12]\d|3[01])\Z")
BLOCKED={".ssh",".gnupg",".git",".obsidian","credentials","secrets"}
MAX_ENTRIES=10000
MAX_SESSIONS=500

class SourceError(ValueError): pass

@dataclass(frozen=True)
class SessionInfo:
    provider:str
    thread:str
    root:Path
    path:Path
    mtime_ns:int
    size:int
    dev:int
    ino:int

    @property
    def label(self): return f"{self.provider} {self.thread[:12]} {datetime.fromtimestamp(self.mtime_ns/1e9):%Y-%m-%d %H:%M} ({self.size//1024} KiB)"

def _raw(value):
    raw=os.fspath(value)
    p=Path(raw)
    w=PureWindowsPath(raw)
    if not p.is_absolute() or raw.startswith(("\\\\","//")) or ".." in p.parts or ".." in w.parts or any(ord(x)<32 for x in raw):
        raise SourceError("UNSAFE_OR_RELATIVE_PATH")
    return p

def _stat(p, dir_only=False):
    try: s=p.lstat()
    except OSError: raise SourceError("SOURCE_UNAVAILABLE") from None
    if stat.S_ISLNK(s.st_mode) or getattr(s,"st_file_attributes",0)&getattr(stat,"FILE_ATTRIBUTE_REPARSE_POINT",0x400):
        raise SourceError("SOURCE_LINK_REJECTED")
    if dir_only:
        if not stat.S_ISDIR(s.st_mode): raise SourceError("SOURCE_NOT_DIRECTORY")
    elif not stat.S_ISREG(s.st_mode) or s.st_nlink!=1:
        raise SourceError("SOURCE_NOT_SINGLE_REGULAR_FILE")
    return s

def _chain(p, final_dir=True):
    for x in reversed(p.parents):
        _stat(x,True)
    return _stat(p,final_dir)

def _root(provider,value):
    if provider not in ROOT_NAMES: raise SourceError("UNKNOWN_PROVIDER")
    p=_raw(value)
    if p.name.casefold()!=ROOT_NAMES[provider] or any(x.casefold() in BLOCKED for x in p.parts):
        raise SourceError("SELECT_EXACT_SESSION_ROOT")
    _chain(p)
    r=p.resolve(strict=True)
    if r!=p or r==r.parent: raise SourceError("SOURCE_ROOT_ALIAS")
    return r

def _identity(s): return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns)

def _expected(provider,root,p):
    try: rel=p.relative_to(root)
    except ValueError: raise SourceError("SOURCE_OUTSIDE_ROOT") from None
    parts=rel.parts
    if provider=="codex" and len(parts)==4 and YEAR.fullmatch(parts[0]) and MONTH.fullmatch(parts[1]) and DAY.fullmatch(parts[2]):
        m=ROLLOUT.fullmatch(parts[3])
        if m: return m.group(1)
    if provider=="agy" and len(parts)==4 and THREAD.fullmatch(parts[0]) and parts[1:]==(".system_generated","logs","transcript.jsonl"):
        return parts[0]
    if provider=="dsh" and len(parts)==3 and DSH_THREAD.fullmatch(parts[1]) and parts[2] in ("session.v4.jsonl","session.v4.jsonl.zstd") and parts[0] not in BLOCKED:
        return parts[1]
    raise SourceError("UNRECOGNIZED_SESSION_LAYOUT")

def discover(provider, root, days=1, *, now=None, target_thread=None):
    """Inspect names and stat only; no file contents. Exact root is user-selected."""
    r=_root(provider,root)
    if days not in (1,3,7): raise SourceError("INVALID_WINDOW")
    if target_thread is not None:
        allowed=DSH_THREAD if provider=="dsh" else THREAD
        if not isinstance(target_thread,str) or not allowed.fullmatch(target_thread): raise SourceError("INVALID_TARGET_THREAD")
    ref=now or datetime.now()
    cutoff=(ref.replace(hour=0,minute=0,second=0,microsecond=0)-timedelta(days=days-1)).timestamp()
    found=[]; count=0
    def entries(d):
        nonlocal count
        _stat(d,True)
        try:
            with os.scandir(d) as it:
                for e in it:
                    count+=1
                    if count>MAX_ENTRIES: raise SourceError("DISCOVERY_LIMIT")
                    yield Path(e.path)
        except OSError: raise SourceError("DISCOVERY_FAILED") from None
    def add(p):
        thread=_expected(provider,r,p)
        if target_thread is not None and thread!=target_thread: return
        _chain(p,False)
        s=_stat(p)
        if target_thread is not None or s.st_mtime>=cutoff:
            if len(found)>=MAX_SESSIONS: raise SourceError("SESSION_LIMIT")
            found.append(SessionInfo(provider,thread,r,p,s.st_mtime_ns,s.st_size,s.st_dev,s.st_ino))
    if provider=="codex":
        for y in entries(r):
            if not YEAR.fullmatch(y.name): continue
            for m in entries(y):
                if not MONTH.fullmatch(m.name): continue
                for d in entries(m):
                    if not DAY.fullmatch(d.name): continue
                    for f in entries(d):
                        if ROLLOUT.fullmatch(f.name): add(f)
    elif provider=="agy":
        for t in entries(r):
            if not THREAD.fullmatch(t.name): continue
            _stat(t,True)
            f=t/".system_generated"/"logs"/"transcript.jsonl"
            if os.path.lexists(f): add(f)
    else:
        for w in entries(r):
            if w.name.startswith("."): continue
            _stat(w,True)
            for t in entries(w):
                if not DSH_THREAD.fullmatch(t.name): continue
                _stat(t,True)
                for name in ("session.v4.jsonl","session.v4.jsonl.zstd"):
                    f=t/name
                    if os.path.lexists(f): add(f)
    if len({x.thread.casefold() for x in found})!=len(found): raise SourceError("DUPLICATE_SESSION_ID")
    return sorted(found,key=lambda x:x.mtime_ns,reverse=True)

def _decompress(data,node_path,limit):
    if node_path is None: raise SourceError("DSH_ZSTD_REQUIRES_EXPLICIT_NODE")
    p=_raw(node_path)
    if p.name.casefold() not in ("node","node.exe"): raise SourceError("INVALID_NODE")
    _chain(p,False)
    script="const z=require('node:zlib'),fs=require('node:fs');const b=fs.readFileSync(0);process.stdout.write(z.zstdDecompressSync(b,{maxOutputLength:"+str(limit)+"}));"
    try:
        # No source path or user-controlled script/arguments; stdin contains selected compressed bytes.
        r=subprocess.run([str(p),"-e",script],input=data,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=15,check=True,shell=False,env=({"SystemRoot":os.environ["SystemRoot"]} if os.name=="nt" and "SystemRoot" in os.environ else {}))
    except (OSError,subprocess.SubprocessError): raise SourceError("DSH_ZSTD_FAILED") from None
    if not r.stdout or len(r.stdout)>limit: raise SourceError("DSH_ZSTD_LIMIT")
    return r.stdout

def read_selected(info,root,*,node_path=None):
    """Read exactly one discovered immutable snapshot; stale metadata forces refresh."""
    if not isinstance(info,SessionInfo): raise SourceError("INVALID_SELECTION")
    r=_root(info.provider,root)
    p=info.path
    if r!=info.root or _expected(info.provider,r,p)!=info.thread:
        raise SourceError("SELECTION_ROOT_MISMATCH")
    s=_chain(p,False)
    expected=(info.dev,info.ino,info.size,info.mtime_ns)
    if _identity(s)!=expected: raise SourceError("SOURCE_CHANGED_REFRESH")
    limit=LIMITS[info.provider]
    if not (0<s.st_size<=limit): raise SourceError("SOURCE_SIZE_LIMIT")
    try:
        with p.open("rb") as f:
            if _identity(os.fstat(f.fileno()))!=expected: raise SourceError("SOURCE_CHANGED_REFRESH")
            data=f.read(limit+1)
            if _identity(os.fstat(f.fileno()))!=expected: raise SourceError("SOURCE_CHANGED_REFRESH")
        if _identity(_chain(p,False))!=expected or len(data)!=s.st_size: raise SourceError("SOURCE_CHANGED_REFRESH")
    except OSError: raise SourceError("SOURCE_READ_FAILED") from None
    if p.suffix==".zstd": data=_decompress(data,node_path,limit)
    try:
        if info.provider=="codex": return parse_codex_rollout(data,max_bytes=limit)
        return parse(info.provider,info.thread,data,max_bytes=limit)
    except ValueError: raise SourceError("SOURCE_FORMAT_UNSUPPORTED_OR_INVALID") from None