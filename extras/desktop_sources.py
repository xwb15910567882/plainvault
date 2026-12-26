"""Opt-in, bounded read-only discovery of explicitly selected local log roots.

Discovery reads names/stat only. Selected native file identity and ancestor
directory identity must remain unchanged throughout bounded reading. No default
home directories, account lookup or background reading.
"""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath
import os
import re
import stat
import subprocess
import threading
import time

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
DSH_TIMEOUT_SECONDS=15
_RESERVED=re.compile(r"(?:CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?\Z",re.I)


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
    directory_identity:tuple[tuple[int,int],...]=()

    @property
    def label(self): return f"{self.provider} {self.thread[:12]} {datetime.fromtimestamp(self.mtime_ns/1e9):%Y-%m-%d %H:%M} ({self.size//1024} KiB)"


def validate_source_path(value, *, allow_relative=False):
    """Pure lexical guard: NO filesystem, drive, network or environment access.

    Reject UNC/device namespace, ADS, ambiguous Windows names, drive-relative
    paths, control characters and traversal before Path can normalize aliases.
    """
    try:
        raw=os.fspath(value)
    except TypeError:
        raise SourceError("UNSAFE_OR_RELATIVE_PATH") from None
    if (not isinstance(raw,str) or not raw.strip() or
            any(ord(x)<32 or ord(x)==127 for x in raw)):
        raise SourceError("UNSAFE_OR_RELATIVE_PATH")
    normalized=raw.replace("\\","/")
    w=PureWindowsPath(raw)
    if normalized.startswith("//") or str(w.drive).startswith("\\\\"):
        raise SourceError("UNSAFE_OR_REMOTE_PATH")
    drive=re.match(r"^[A-Za-z]:/",normalized)
    tail=normalized[3:] if drive else normalized
    if ":" in tail or (w.drive and not drive):
        raise SourceError("UNSAFE_OR_REMOTE_PATH")
    p=Path(raw)
    if not p.is_absolute() and (not allow_relative or w.root or w.drive):
        raise SourceError("UNSAFE_OR_RELATIVE_PATH")
    # Empty components at the beginning/end are filesystem separators, not
    # names. Interior traversal and Windows normalization aliases are unsafe.
    for part in (x for x in tail.split("/") if x):
        if (part in (".","..") or part.endswith((" ",".")) or
                any(ch in '<>:"|?*' for ch in part) or _RESERVED.fullmatch(part.split('.',1)[0].rstrip())):
            raise SourceError("UNSAFE_OR_RELATIVE_PATH")
    return p


def _drive_type(path):
    # Windows drive metadata (local fixed/removable/optical/RAM drives). Query
    # BEFORE lstat/scandir/open; a mapped SMB drive is DRIVE_REMOTE (4).
    if os.name!="nt":
        return 3
    try:
        import ctypes
        kernel=ctypes.WinDLL("kernel32",use_last_error=True)
        get_type=kernel.GetDriveTypeW
        get_type.argtypes=[ctypes.c_wchar_p]
        get_type.restype=ctypes.c_uint
        return int(get_type(path.anchor))
    except (OSError,AttributeError,ValueError):
        raise SourceError("LOCAL_DRIVE_UNVERIFIED") from None


def assert_local_source_path(value):
    p=validate_source_path(value)
    if _drive_type(p) not in (2,3,5,6):
        raise SourceError("UNSAFE_OR_REMOTE_PATH")
    return p


def _raw(value):
    return assert_local_source_path(value)


def _validate_stat(s,dir_only=False):
    if stat.S_ISLNK(s.st_mode) or getattr(s,"st_file_attributes",0)&getattr(stat,"FILE_ATTRIBUTE_REPARSE_POINT",0x400):
        raise SourceError("SOURCE_LINK_REJECTED")
    if dir_only:
        if not stat.S_ISDIR(s.st_mode):
            raise SourceError("SOURCE_NOT_DIRECTORY")
    elif not stat.S_ISREG(s.st_mode) or s.st_nlink!=1:
        raise SourceError("SOURCE_NOT_SINGLE_REGULAR_FILE")
    if not s.st_ino:
        raise SourceError("SOURCE_IDENTITY_UNAVAILABLE")
    return s


def _stat(p,dir_only=False,*,missing_ok=False):
    try:
        s=p.lstat()
    except FileNotFoundError:
        if missing_ok:
            return None
        raise SourceError("SOURCE_UNAVAILABLE") from None
    except OSError:
        raise SourceError("SOURCE_UNAVAILABLE") from None
    return _validate_stat(s,dir_only)


def _dir_id(s):
    return (s.st_dev,s.st_ino)


def _dirs(p, *, include_self=False, missing_ok=False):
    assert_local_source_path(p)
    result=[]
    parents=list(reversed(p.parents))
    if include_self:
        parents.append(p)
    for x in parents:
        st=_stat(x,True,missing_ok=missing_ok)
        if st is None:
            return None
        result.append(_dir_id(st))
    return tuple(result)


def _snapshot(p, *, missing_ok=False):
    # All ancestor components MUST be directories, non-reparse and identified,
    # before even lstat of the leaf. Never probe lexists through a junction.
    dirs=_dirs(p,missing_ok=missing_ok)
    if dirs is None:
        return None
    s=_stat(p,missing_ok=missing_ok)
    if s is None:
        return None
    return dirs,s


def _chain(p,final_dir=True):
    if final_dir:
        _dirs(p,include_self=True)
        return _stat(p,True)
    return _snapshot(p)[1]


def _root_lexical(provider,value):
    if provider not in ROOT_NAMES:
        raise SourceError("UNKNOWN_PROVIDER")
    p=validate_source_path(value)
    if p.name.casefold()!=ROOT_NAMES[provider] or any(x.casefold() in BLOCKED for x in p.parts) or p==p.parent:
        raise SourceError("SELECT_EXACT_SESSION_ROOT")
    return p


def _root(provider,value):
    p=_root_lexical(provider,value)
    assert_local_source_path(p)
    _dirs(p,include_self=True)
    return p


def _identity(s): return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns)


def _expected(provider,root,p):
    try:
        rel=p.relative_to(root)
    except ValueError:
        raise SourceError("SOURCE_OUTSIDE_ROOT") from None
    parts=rel.parts
    if provider=="codex" and len(parts)==4 and YEAR.fullmatch(parts[0]) and MONTH.fullmatch(parts[1]) and DAY.fullmatch(parts[2]):
        m=ROLLOUT.fullmatch(parts[3])
        if m:return m.group(1)
    if provider=="agy" and len(parts)==4 and THREAD.fullmatch(parts[0]) and parts[1:]==(".system_generated","logs","transcript.jsonl"):
        return parts[0]
    if provider=="dsh" and len(parts)==3 and DSH_THREAD.fullmatch(parts[1]) and parts[2] in ("session.v4.jsonl","session.v4.jsonl.zstd") and parts[0].casefold() not in BLOCKED:
        return parts[1]
    raise SourceError("UNRECOGNIZED_SESSION_LAYOUT")


def discover(provider,root,days=1,*,now=None,target_thread=None):
    """Inspect names and stat only; exact user-selected root."""
    # Complete caller-supplied lexical checks before any filesystem metadata.
    r=_root_lexical(provider,root)
    if type(days) is not int or days not in (1,3,7):
        raise SourceError("INVALID_WINDOW")
    if target_thread is not None:
        allowed=DSH_THREAD if provider=="dsh" else THREAD
        if not isinstance(target_thread,str) or not allowed.fullmatch(target_thread):
            raise SourceError("INVALID_TARGET_THREAD")
    assert_local_source_path(r)
    root_ids=_dirs(r,include_self=True)
    ref=now or datetime.now()
    cutoff=(ref.replace(hour=0,minute=0,second=0,microsecond=0)-timedelta(days=days-1)).timestamp()
    found=[];count=0

    def bound(dirs):
        if dirs[:len(root_ids)]!=root_ids:
            raise SourceError("SOURCE_CHANGED_REFRESH")

    def entries(d):
        nonlocal count
        validate_source_path(d)
        before=_dirs(d,include_self=True)
        bound(before)
        paths=[]
        try:
            with os.scandir(d) as it:
                for e in it:
                    count+=1
                    if count>MAX_ENTRIES:
                        raise SourceError("DISCOVERY_LIMIT")
                    paths.append(Path(e.path))
        except OSError:
            raise SourceError("DISCOVERY_FAILED") from None
        if _dirs(d,include_self=True)!=before:
            raise SourceError("SOURCE_CHANGED_REFRESH")
        return paths

    def add(p,*,optional=False):
        p=validate_source_path(p)
        thread=_expected(provider,r,p)
        if target_thread is not None and thread!=target_thread:
            return
        snap=_snapshot(p,missing_ok=optional)
        if snap is None:return
        dirs,s=snap
        bound(dirs)
        if target_thread is not None or s.st_mtime>=cutoff:
            if len(found)>=MAX_SESSIONS:
                raise SourceError("SESSION_LIMIT")
            found.append(SessionInfo(provider,thread,r,p,s.st_mtime_ns,s.st_size,s.st_dev,s.st_ino,dirs))

    if provider=="codex":
        for y in entries(r):
            if not YEAR.fullmatch(y.name):continue
            for m in entries(y):
                if not MONTH.fullmatch(m.name):continue
                for d in entries(m):
                    if not DAY.fullmatch(d.name):continue
                    for f in entries(d):
                        if ROLLOUT.fullmatch(f.name):add(f)
    elif provider=="agy":
        for t in entries(r):
            if not THREAD.fullmatch(t.name):continue
            add(t/".system_generated"/"logs"/"transcript.jsonl",optional=True)
    else:
        for w in entries(r):
            if w.name.startswith(".") or w.name.casefold() in BLOCKED:continue
            for t in entries(w):
                if not DSH_THREAD.fullmatch(t.name):continue
                for name in ("session.v4.jsonl","session.v4.jsonl.zstd"):
                    add(t/name,optional=True)
    if _dirs(r,include_self=True)!=root_ids:
        raise SourceError("SOURCE_CHANGED_REFRESH")
    if len({x.thread.casefold() for x in found})!=len(found):
        raise SourceError("DUPLICATE_SESSION_ID")
    return sorted(found,key=lambda x:x.mtime_ns,reverse=True)


def _node_path(value):
    # Caller must explicitly select a TRUSTED installed local Node executable.
    # Its publisher/binary trust is not inferred from the filename.
    if value is None:
        raise SourceError("DSH_ZSTD_REQUIRES_EXPLICIT_NODE")
    p=validate_source_path(value)
    if p.name.casefold() not in ("node","node.exe"):
        raise SourceError("INVALID_NODE")
    assert_local_source_path(p)
    return p


def _decompress(data,node_path,limit):
    p=_node_path(node_path)
    if type(limit) is not int or not 0<limit<=LIMITS["dsh"] or not isinstance(data,bytes) or not 0<len(data)<=LIMITS["dsh"]:
        raise SourceError("DSH_ZSTD_LIMIT")
    dirs,st=_snapshot(p)
    before=_identity(st)
    script="const z=require('node:zlib'),fs=require('node:fs');const b=fs.readFileSync(0);process.stdout.write(z.zstdDecompressSync(b,{maxOutputLength:"+str(limit)+"}));"
    env={"SystemRoot":os.environ["SystemRoot"]} if os.name=="nt" and "SystemRoot" in os.environ else {}
    try:
        proc=subprocess.Popen([str(p),"-e",script],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL,shell=False,env=env,cwd=str(p.parent))
    except OSError:
        raise SourceError("DSH_ZSTD_FAILED") from None
    captured={}
    errors=[]
    def feed():
        try:
            if proc.stdin.write(data)!=len(data):
                raise OSError("short stdin")
            proc.stdin.close()
        except (OSError,ValueError,AttributeError):
            errors.append("input")
    def collect():
        try:
            # Host-side hard limit even if a selected executable disregards
            # Node's zstd maxOutputLength. Never use unbounded communicate().
            captured["data"]=proc.stdout.read(limit+1)
        except (OSError,ValueError,AttributeError):
            errors.append("output")
    writer=threading.Thread(target=feed,daemon=True)
    reader=threading.Thread(target=collect,daemon=True)
    deadline=time.monotonic()+DSH_TIMEOUT_SECONDS
    writer.start();reader.start()
    reason=None
    try:
        reader.join(max(0,deadline-time.monotonic()))
        if reader.is_alive():
            reason="DSH_ZSTD_FAILED"
        elif len(captured.get("data",b""))>limit:
            reason="DSH_ZSTD_LIMIT"
        else:
            try:
                rc=proc.wait(timeout=max(0,deadline-time.monotonic()))
            except (subprocess.TimeoutExpired,OSError,ValueError):
                reason="DSH_ZSTD_FAILED"
            else:
                writer.join(max(0,deadline-time.monotonic()))
                if rc!=0 or writer.is_alive() or errors or not captured.get("data"):
                    reason="DSH_ZSTD_FAILED"
    finally:
        if reason is not None or proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=1)
            except (OSError,subprocess.SubprocessError):
                pass
        writer.join(.5);reader.join(.5)
        for stream,thread in ((proc.stdin,writer),(proc.stdout,reader)):
            if not thread.is_alive():
                try:stream.close()
                except (OSError,ValueError):pass
    if reason is not None:
        raise SourceError(reason)
    after_dirs,after_st=_snapshot(p)
    if after_dirs!=dirs or _identity(after_st)!=before:
        raise SourceError("SOURCE_CHANGED_REFRESH")
    return captured["data"]


def read_selected(info,root,*,node_path=None):
    """Read one selected snapshot; stale root/ancestor/file identity requires refresh."""
    if not isinstance(info,SessionInfo):
        raise SourceError("INVALID_SELECTION")
    # All caller-supplied paths and layout must be safe BEFORE even touching
    # the authorized root. Never stat a forged outside/UNC selection.
    r=_root_lexical(info.provider,root)
    claimed=_root_lexical(info.provider,info.root)
    p=validate_source_path(info.path)
    if r!=claimed or _expected(info.provider,r,p)!=info.thread:
        raise SourceError("SELECTION_ROOT_MISMATCH")
    if p.suffix==".zstd":
        node_path=_node_path(node_path)
    assert_local_source_path(r)
    assert_local_source_path(p)
    expected=(info.dev,info.ino,info.size,info.mtime_ns)
    dirs=info.directory_identity
    def verify_path():
        actual_dirs,st=_snapshot(p)
        if not dirs or actual_dirs!=dirs or _identity(st)!=expected:
            raise SourceError("SOURCE_CHANGED_REFRESH")
        return st
    st=verify_path()
    limit=LIMITS[info.provider]
    if not 0<st.st_size<=limit:
        raise SourceError("SOURCE_SIZE_LIMIT")
    try:
        with p.open("rb") as f:
            if _identity(_validate_stat(os.fstat(f.fileno())))!=expected:
                raise SourceError("SOURCE_CHANGED_REFRESH")
            verify_path()
            data=f.read(limit+1)
            if _identity(_validate_stat(os.fstat(f.fileno())))!=expected:
                raise SourceError("SOURCE_CHANGED_REFRESH")
        verify_path()
        if len(data)!=st.st_size:
            raise SourceError("SOURCE_CHANGED_REFRESH")
    except OSError:
        raise SourceError("SOURCE_READ_FAILED") from None
    if p.suffix==".zstd":
        data=_decompress(data,node_path,limit)
        verify_path()
    try:
        if info.provider=="codex":
            rows=parse_codex_rollout(data,max_bytes=limit,thread_id=info.thread,strict_native=True)
        else:
            rows=parse(info.provider,info.thread,data,max_bytes=limit,strict_native=True)
    except ValueError:
        raise SourceError("SOURCE_FORMAT_UNSUPPORTED_OR_INVALID") from None
    verify_path()
    return rows
