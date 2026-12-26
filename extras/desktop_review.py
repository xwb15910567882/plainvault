"""Optional local desktop review with source-bound inspection and recovery.

Review tickets bind the exact candidate, database identity, review generation,
and observed state. They are an in-process explicit inspection contract, not a
cryptographic signature against an attacker controlling the whole local host.
Legacy approvals without a source binding must be explicitly re-reviewed.
"""
from __future__ import annotations
from contextlib import closing,contextmanager
from dataclasses import dataclass
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import uuid

from closeout.boundaries import ensure_safe_db_path,ensure_within_root,validate_allowed_root
from closeout.privacy import is_safe_for_screening,has_explicit_sensitive_pattern
from closeout.store import _fp,_input,SOURCE,PROVIDERS,DESKTOP_OBSERVATION_SCHEMA
from .desktop_sources import validate_source_path,assert_local_source_path
from .desktop_review_schema import tables,prepare

HIDDEN="原文含隐私、超长或未经核实的来源，已隐藏；不得批准或恢复。"
SOURCE_HIDDEN="[来源已隐藏]"
HASH=re.compile(r"[0-9a-f]{64}\Z")
UUID=re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")
STEP=re.compile(r"\d{1,9}:(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[_-]\d{2}:\d{2}))\Z")
SIMPLE_ID=re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,26}\Z")
SEQ=re.compile(r"(?:(?:msg|line):)?\d{1,9}\Z")
LEGACY_CODEX_LINE=re.compile(r"line:\d{1,9}\Z")
DECISIONS={"approved","rejected","needs_source"}
NOTE="人工逐条核对"


def desktop_safe(text):
    return bool(isinstance(text,str) and text.strip() and is_safe_for_screening(text))


def _digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode("utf-8")).hexdigest()


def _stamp():
    return datetime.now(timezone.utc).isoformat()


def _hash_ok(value): return isinstance(value,str) and HASH.fullmatch(value) is not None


def _time_ok(value):
    try:
        if not isinstance(value,str) or len(value)>60:return False
        d=datetime.fromisoformat(value.replace("Z","+00:00"))
        return d.tzinfo is not None
    except ValueError:return False


def _source_id(value,*,thread=False,provider=None,allow_legacy_locator=False):
    # Known structured locators are not free-form text. Reject other long keys;
    # apply the same content privacy gate to short non-structural identifiers.
    if not isinstance(value,str) or not SOURCE.fullmatch(value) or "@" in value:return False
    # Old Codex line offsets did not establish native request/response pairing.
    # Preserve bounded historical locators only for reading history, never as
    # verified source evidence for new approval, recovery or export.
    if not thread and provider=="codex" and value.lower().startswith("line:"):
        return allow_legacy_locator and LEGACY_CODEX_LINE.fullmatch(value) is not None
    if UUID.fullmatch(value):return True
    if thread and value.startswith("session-") and provider in ("dsh","agy"):
        suffix=value[8:]
        if UUID.fullmatch(suffix):return True
        if provider=="dsh" and re.fullmatch(r"[A-Za-z0-9_-]{8,24}",suffix):
            return not has_explicit_sensitive_pattern(value)
    if not thread:
        if SEQ.fullmatch(value):return True
        if provider=="agy":
            m=STEP.fullmatch(value)
            if m:return _time_ok(m.group(1).replace("_","+"))
        parts=value.split(":")
        if len(parts)==2 and all(UUID.fullmatch(x) for x in parts):return True
    return bool(SIMPLE_ID.fullmatch(value) and desktop_safe(value))


def _source_safe(provider,thread,mid,*,allow_legacy_locator=False):
    return (isinstance(provider,str) and provider in PROVIDERS and
            _source_id(thread,thread=True,provider=provider) and
            _source_id(mid,provider=provider,allow_legacy_locator=allow_legacy_locator))


def _is_link(s):
    return stat.S_ISLNK(s.st_mode) or bool(getattr(s,"st_file_attributes",0)&getattr(stat,"FILE_ATTRIBUTE_REPARSE_POINT",0x400))


def _directory_chain(p):
    for part in (*reversed(p.parents),p):
        try:s=part.lstat()
        except OSError:raise ValueError("UNSAFE_OR_MISSING_DIRECTORY") from None
        if _is_link(s) or not stat.S_ISDIR(s.st_mode):raise ValueError("UNSAFE_DIRECTORY_CHAIN")


def isolated_work_root(root,sources=()):
    # Validate *all* raw strings lexically before any lstat/resolve or drive I/O.
    raw=validate_source_path(root)
    srcs=[validate_source_path(s) for s in sources]
    assert_local_source_path(raw)
    for s in srcs:assert_local_source_path(s)
    _directory_chain(raw)
    r=validate_allowed_root(raw)
    for raw_source in srcs:
        _directory_chain(raw_source)
        s=raw_source.resolve(strict=True)
        if r.is_relative_to(s) or s.is_relative_to(r):raise ValueError("WORK_ROOT_OVERLAPS_SOURCE")
    for p in (r,*r.parents):
        if any(os.path.lexists(p/x) for x in (".git","AGENTS.md","AI-POLICY.md",".obsidian","01-Profile-个人档案","02-Projects-项目","USER.md")):
            raise ValueError("WORK_ROOT_MUST_BE_OUTSIDE_VAULT_AND_REPO")
    return r


def _regular(p):
    try:s=p.lstat()
    except OSError:raise ValueError("UNSAFE_OR_MISSING_FILE") from None
    if _is_link(s) or not stat.S_ISREG(s.st_mode) or s.st_nlink!=1:
        raise ValueError("UNSAFE_OR_LINKED_FILE")
    return s


def _file_identity(p):
    s=_regular(p)
    if not s.st_ino:raise ValueError("DB_FILE_IDENTITY_UNAVAILABLE")
    return _digest([str(p),s.st_dev,s.st_ino])


def _sidefiles(p):
    for suffix in ("-wal","-shm","-journal"):
        x=Path(str(p)+suffix)
        if os.path.lexists(x):_regular(x)


def _path(root,db,must_exist=True):
    raw_root=validate_source_path(root)
    raw=validate_source_path(db,allow_relative=True)
    r=isolated_work_root(raw_root)
    raw=raw if raw.is_absolute() else r/raw
    if raw.parent!=r:raise ValueError("REVIEW_DB_MUST_BE_IN_WORK_ROOT")
    assert_local_source_path(raw)
    p=ensure_safe_db_path(r,raw,must_exist=must_exist)
    if os.path.lexists(p):_regular(p)
    _sidefiles(p)
    return p


@contextmanager
def _transaction(root,db,*,write=False,init=False):
    p=_path(root,db)
    identity=_file_identity(p)
    conn=None
    try:
        conn=sqlite3.connect(p.as_uri()+("?mode=rw" if write else "?mode=ro"),uri=True,
                             isolation_level=None,timeout=4)
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        if _file_identity(p)!=identity:raise ValueError("DB_REPLACED")
        _sidefiles(p)
        known=tables(conn)
        meta_was_present="desktop_review_meta" in known
        if init:
            if not write:raise ValueError("INTERNAL_MIGRATION_MODE")
            known=prepare(conn)
            if not meta_was_present:
                conn.execute("INSERT INTO desktop_review_meta VALUES(1,?)",(uuid.uuid4().hex,))
        db_id=None
        if "desktop_review_meta" in known:
            metas=conn.execute("SELECT id,db_id FROM desktop_review_meta").fetchall()
            if len(metas)!=1 or metas[0]["id"]!=1 or not re.fullmatch(r"[0-9a-f]{32}",str(metas[0]["db_id"])):
                raise ValueError("INVALID_REVIEW_DB_IDENTITY")
            db_id=metas[0]["db_id"]
        yield conn,p,identity,db_id,known
        if _file_identity(p)!=identity:raise ValueError("DB_REPLACED")
        _sidefiles(p)
        if write:tables(conn)
        conn.commit()
    except sqlite3.DatabaseError:
        if conn is not None:conn.rollback()
        raise ValueError("REVIEW_DATABASE_REJECTED_OR_BUSY") from None
    except BaseException:
        if conn is not None:conn.rollback()
        raise
    finally:
        if conn is not None:conn.close()


def _db(root,db,must_exist=True):
    p=_path(root,db,must_exist)
    if os.path.lexists(p):
        with _transaction(root,p):pass
    elif must_exist:raise ValueError("REVIEW_DATABASE_MISSING")
    return p


def select_review_db(root,selected=None):
    if selected is not None:
        # Lexical check first, including an explicitly supplied old DB path.
        validate_source_path(selected,allow_relative=True)
    r=isolated_work_root(root)
    names=("review.sqlite","desktop-review.sqlite")
    existing=[r/name for name in names if os.path.lexists(r/name)]
    if selected is not None:
        p=_db(r,selected,False)
        if not p.exists() and existing:
            raise ValueError("EXISTING_REVIEW_DATABASE_CHOOSE_IT_EXPLICITLY")
        return p
    if len(existing)>1:raise ValueError("AMBIGUOUS_REVIEW_DATABASE_CHOOSE_EXPLICITLY")
    return _db(r,existing[0] if existing else r/"desktop-review.sqlite",False)


def _binding(cx,known,fp):
    if "desktop_review_binding" not in known:return None
    r=cx.execute("SELECT * FROM desktop_review_binding WHERE fingerprint=?",(fp,)).fetchone()
    return dict(r) if r else None


def _observations(cx,known,row):
    if "desktop_observation" not in known:return []
    found=[dict(x) for x in cx.execute(
        "SELECT provider,thread,message_id,fingerprint,state FROM desktop_observation WHERE fingerprint=? ORDER BY provider,thread,message_id LIMIT 1001",
        (row["fingerprint"],))]
    if len(found)>1000:raise ValueError("OBSERVATION_BOUND_EXCEEDED")
    for item in found:
        if (item["fingerprint"]!=row["fingerprint"] or
            item["state"] not in ("observed","revisit_required") or
            not _source_safe(item["provider"],item["thread"],item["message_id"],allow_legacy_locator=True)):
            raise ValueError("INVALID_SOURCE_OBSERVATION")
    return found


def _revisits(row,observations):
    canonical=(row["provider"],row["thread"],row["message_id"])
    return [o for o in observations if o["state"]=="revisit_required" and
            (o["provider"],o["thread"],o["message_id"])!=canonical and
            _source_safe(o["provider"],o["thread"],o["message_id"])]


def _row(cx,known,fp,*,text=False):
    if not _hash_ok(fp):raise ValueError("INVALID_FINGERPRINT")
    fields="c.fingerprint,c.provider,c.thread,c.message_id,c.status"+(",c.text" if text else "")
    if "review_decision" in known:
        sql=f"SELECT {fields},d.decision,d.note,d.decided_at,d.exported FROM candidate c LEFT JOIN review_decision d ON c.fingerprint=d.fingerprint WHERE c.fingerprint=?"
    else:
        sql=f"SELECT {fields},NULL decision,NULL note,NULL decided_at,NULL exported FROM candidate c WHERE c.fingerprint=?"
    result=cx.execute(sql,(fp,)).fetchone()
    if result is None:raise ValueError("CANDIDATE_MISSING")
    r=dict(result)
    if r["status"] not in ("待确认","待核"):raise ValueError("INVALID_CANDIDATE_STATE")
    if r["decision"] is not None:
        if (r["decision"] not in DECISIONS or not isinstance(r["note"],str) or
            not _time_ok(r["decided_at"]) or type(r["exported"]) is not int or r["exported"] not in (0,1)):
            raise ValueError("INVALID_REVIEW_STATE")
    b=_binding(cx,known,fp)
    obs=_observations(cx,known,r)
    hist=(cx.execute("SELECT COUNT(*) FROM desktop_review_history WHERE fingerprint=?",(fp,)).fetchone()[0]
          if "desktop_review_history" in known else 0)
    return r,b,obs,hist


def _review_state(row,binding,obs):
    d=row["decision"]
    if d is None:
        if binding is not None:raise ValueError("ORPHAN_REVIEW_BINDING")
        return "pending"
    if row["exported"]!=0:return None
    if d=="needs_source":return "needs_source"
    if d=="approved" and binding is None:return "legacy_unbound"
    if d=="rejected" and _revisits(row,obs):return "revisit_rejected"
    return None


def _snapshot(row,binding,obs,hist):
    data=[row[k] for k in ("fingerprint","provider","thread","message_id","status","decision","decided_at","exported")]
    data.append(_fp(row["note"]) if row["note"] is not None else None)
    return _digest([data,binding,obs,hist])


def _source_consistent(row,obs):
    # A legacy candidate may have no observation table/row. Once observations
    # exist for this fingerprint, its canonical location must still be present.
    canonical=(row["provider"],row["thread"],row["message_id"])
    return not obs or any((o["provider"],o["thread"],o["message_id"])==canonical for o in obs)


def _public_row(row,binding,obs,hist,identity,db_id):
    safe_source=_source_safe(row["provider"],row["thread"],row["message_id"]) and _source_consistent(row,obs)
    n=len(_revisits(row,obs))
    return {"fingerprint":row["fingerprint"],
            "provider":row["provider"] if safe_source else SOURCE_HIDDEN,
            "thread":row["thread"] if safe_source else SOURCE_HIDDEN,
            "message_id":row["message_id"] if safe_source else SOURCE_HIDDEN,
            "status":row["status"],"review_state":_review_state(row,binding,obs),
            "new_observation_count":n,
            "observation_notice":"有其他已观察出处，需人工明确复审；未改变原决定。" if n else "",
            "source_safe":safe_source,"_snapshot":_snapshot(row,binding,obs,hist),
            "_db_identity":identity,"_db_id":db_id}


def list_review_rows(root,db,*,include_reopenable=True):
    p=_db(root,db,False)
    if not p.exists():return []
    with _transaction(root,p) as (cx,_,identity,db_id,known):
        if "review_decision" in known:
            query=("SELECT c.fingerprint FROM candidate c LEFT JOIN review_decision d ON c.fingerprint=d.fingerprint "
                   "WHERE d.fingerprint IS NULL OR d.exported=0 ORDER BY c.rowid LIMIT 1001")
        else:query="SELECT fingerprint FROM candidate ORDER BY rowid LIMIT 1001"
        found=cx.execute(query).fetchall()
        if len(found)>1000:raise ValueError("REVIEW_LIST_BOUND_EXCEEDED")
        result=[]
        for (fp,) in found:
            row,b,obs,hist=_row(cx,known,fp)
            public=_public_row(row,b,obs,hist,identity,db_id)
            if public["review_state"]=="pending" or (include_reopenable and public["review_state"]):
                result.append(public)
        return result


@dataclass(frozen=True)
class ReviewTicket:
    fingerprint:str
    db_identity:str
    db_id:str
    snapshot:str
    review_state:str
    safe:bool


def _valid_body(row,obs):
    t=row.get("text")
    if not isinstance(t,str) or _fp(t)!=row["fingerprint"]:
        raise ValueError("STALE_OR_TAMPERED_CANDIDATE")
    return desktop_safe(t) and _source_safe(row["provider"],row["thread"],row["message_id"]) and _source_consistent(row,obs)


def inspect_review_row(root,db,fp,*,expected=None):
    # In-place schema addition happens only on explicit inspect/review, never
    # creating a second database or treating old approval as a new binding.
    with _transaction(root,db,write=True,init=True) as (cx,_,identity,db_id,known):
        row,b,obs,hist=_row(cx,known,fp,text=True)
        public=_public_row(row,b,obs,hist,identity,db_id)
        if not public["review_state"]:raise ValueError("NOT_REVIEWABLE")
        if expected is not None:
            if (not isinstance(expected,dict) or expected.get("fingerprint")!=fp or
                expected.get("_snapshot")!=public["_snapshot"] or expected.get("_db_identity")!=identity or
                (expected.get("_db_id") is not None and expected.get("_db_id")!=db_id)):
                raise ValueError("STALE_LIST_REVIEW_AGAIN")
        safe=_valid_body(row,obs)
        ticket=ReviewTicket(fp,identity,db_id,public["_snapshot"],public["review_state"],safe)
        record={**public,"safe":safe,"text":row["text"] if safe else HIDDEN}
        return record,ticket


def _check_ticket(ticket,fp,identity,db_id,row,b,obs,hist):
    if (type(ticket) is not ReviewTicket or ticket.fingerprint!=fp or
        ticket.db_identity!=identity or ticket.db_id!=db_id or
        ticket.snapshot!=_snapshot(row,b,obs,hist) or
        ticket.review_state!=_review_state(row,b,obs) or ticket.safe is not _valid_body(row,obs)):
        raise ValueError("STALE_OR_UNSAFE_REVIEW_TICKET")


def _new_binding(row,db_id,identity,decision,note,stamp):
    # An unsafe legacy source can be rejected/deferred without copying its raw identifiers.
    # The exact values remain bound by digests, never by a redacted display string.
    safe_source=_source_safe(row["provider"],row["thread"],row["message_id"])
    source={k:row[k] if safe_source else "sha256:"+_digest(row[k]) for k in ("provider","thread","message_id")}
    fields={"fingerprint":row["fingerprint"],"db_id":db_id,"file_identity":identity,**source,"candidate_status":row["status"],
            "decision":decision,"note_sha256":_fp(note),"decided_at":stamp}
    return {**fields,"binding_sha256":_digest(fields)}


def _is_binding(row,binding,db_id,identity):
    return binding is not None and binding==_new_binding(row,db_id,identity,row["decision"],row["note"],row["decided_at"])


def decide_batch(root,db,decisions,inspected):
    """Only explicit source-bound pending tickets; one transaction, no fingerprint-only approval."""
    if not isinstance(decisions,list) or not 1<=len(decisions)<=100 or not isinstance(inspected,dict):
        raise ValueError("INVALID_REVIEW_BATCH")
    if any(not isinstance(d,tuple) or len(d)!=2 or not _hash_ok(d[0]) or d[1] not in DECISIONS
           or type(inspected.get(d[0])) is not ReviewTicket for d in decisions):
        raise ValueError("REVIEW_EACH_ORIGINAL_FIRST")
    if len({x[0] for x in decisions})!=len(decisions):raise ValueError("DUPLICATE_DECISION")
    with _transaction(root,db,write=True,init=True) as (cx,_,identity,db_id,known):
        stamp=_stamp()
        for fp,decision in decisions:
            row,b,obs,hist=_row(cx,known,fp,text=True)
            t=inspected[fp]
            _check_ticket(t,fp,identity,db_id,row,b,obs,hist)
            if row["decision"] is not None:raise ValueError("EXPLICIT_REOPEN_REQUIRED")
            if decision=="approved" and not t.safe:raise ValueError("STALE_OR_UNSAFE_CANDIDATE")
            cx.execute("INSERT INTO review_decision(fingerprint,decision,note,decided_at,exported) VALUES(?,?,?,?,0)",
                       (fp,decision,NOTE,stamp))
            binding=_new_binding(row,db_id,identity,decision,NOTE,stamp)
            cx.execute("INSERT INTO desktop_review_binding VALUES(?,?,?,?,?,?,?,?,?,?,?)",tuple(binding.values()))


def reopen_review(root,db,ticket):
    """Archive a prior unexported decision; reinspection after reopening is mandatory."""
    if type(ticket) is not ReviewTicket:raise ValueError("REVIEW_EACH_ORIGINAL_FIRST")
    fp=ticket.fingerprint
    with _transaction(root,db,write=True,init=True) as (cx,_,identity,db_id,known):
        row,b,obs,hist=_row(cx,known,fp,text=True)
        _check_ticket(ticket,fp,identity,db_id,row,b,obs,hist)
        state=_review_state(row,b,obs)
        if state not in ("needs_source","legacy_unbound","revisit_rejected") or row["exported"]!=0:
            raise ValueError("NOT_EXPLICITLY_REOPENABLE")
        if b is not None and not _is_binding(row,b,db_id,identity):raise ValueError("STALE_APPROVAL_BINDING")
        # Preserve a digest of previous metadata and exact note, without duplicating
        # possible old unsafe note plaintext. No claimed source for legacy unbound.
        cx.execute("INSERT INTO desktop_review_history(fingerprint,decision,note_sha256,decided_at,archived_at,binding_sha256,observation_sha256) VALUES(?,?,?,?,?,?,?)",
                   (fp,row["decision"],_fp(row["note"]),row["decided_at"],_stamp(),b["binding_sha256"] if b else None,_digest(obs)))
        cx.execute("DELETE FROM desktop_review_binding WHERE fingerprint=?",(fp,))
        if cx.execute("DELETE FROM review_decision WHERE fingerprint=? AND exported=0",(fp,)).rowcount!=1:
            raise ValueError("STALE_REVIEW_DECISION")
        if "desktop_observation" in known:
            cx.execute("UPDATE desktop_observation SET state='observed' WHERE fingerprint=? AND state='revisit_required'",(fp,))


def _key(pointer):
    try:k=tuple(pointer[x] for x in ("provider","thread","message_id","fingerprint"))
    except (KeyError,TypeError):raise ValueError("INVALID_POINTER") from None
    if not _source_safe(*k[:3],allow_legacy_locator=True) or not _hash_ok(k[3]):raise ValueError("INVALID_POINTER")
    return k


def list_excluded(root,db):
    p=_db(root,db,False)
    if not p.exists():return []
    with _transaction(root,p) as (cx,_,identity,db_id,known):
        if "desktop_excluded" not in known:return []
        out=[]
        for r in cx.execute("SELECT provider,thread,message_id,fingerprint,reason,state FROM desktop_excluded WHERE state='pending' ORDER BY rowid LIMIT 1000"):
            row=dict(r);_key(row)
            if row["reason"] not in ("privacy","length","selector"):raise ValueError("INVALID_POINTER")
            out.append({**row,"_db_identity":identity,"_db_id":db_id})
        return out


def _excluded_original(pointer,rows,source_provider,source_thread):
    k=_key(pointer)
    if source_provider!=k[0] or source_thread!=k[1]:raise ValueError("EXCLUDED_SOURCE_MISMATCH")
    rows=_input(rows)
    match=[t for mid,t in rows if mid==k[2] and _fp(t)==k[3]]
    if len(match)!=1:raise ValueError("EXCLUDED_ORIGINAL_CHANGED_OR_MISSING")
    return k,match[0]


def inspect_excluded(pointer,rows,*,source_provider=None,source_thread=None):
    """Return only a gate-passed selector exclusion, never private/length raw text."""
    k,text=_excluded_original(pointer,rows,source_provider,source_thread)
    return text if pointer.get("reason")=="selector" and _source_safe(*k[:3]) and desktop_safe(text) else HIDDEN


def resolve_excluded(root,db,pointer,rows,*,recover,source_provider=None,source_thread=None):
    if type(recover) is not bool:raise ValueError("EXPLICIT_REVIEW_REQUIRED")
    k,text=_excluded_original(pointer,rows,source_provider,source_thread)
    with _transaction(root,db,write=True,init=True) as (cx,_,identity,db_id,known):
        if (pointer.get("_db_identity")!=identity or
            (pointer.get("_db_id") is not None and pointer["_db_id"]!=db_id)):
            raise ValueError("EXCLUDED_DB_REPLACED")
        row=cx.execute("SELECT reason,state FROM desktop_excluded WHERE provider=? AND thread=? AND message_id=? AND fingerprint=?",k).fetchone()
        if row is None or row["state"]!="pending" or row["reason"]!=pointer.get("reason"):
            raise ValueError("EXCLUDED_ALREADY_RESOLVED_OR_MISSING")
        if recover:
            if row["reason"]!="selector" or not desktop_safe(text):raise ValueError("PRIVACY_OR_LENGTH_BLOCK_CANNOT_EXPORT")
            if not _source_safe(*k[:3]):raise ValueError("UNVERIFIED_LEGACY_SOURCE_CANNOT_RECOVER")
            # If a fingerprint already exists, do not replace its canonical provenance.
            prior=cx.execute("SELECT provider,thread,message_id,text FROM candidate WHERE fingerprint=?",(k[3],)).fetchone()
            if prior is not None and (_fp(prior["text"])!=k[3] or not _source_safe(prior["provider"],prior["thread"],prior["message_id"])):raise ValueError("STALE_CANDIDATE")
            cx.execute("INSERT OR IGNORE INTO candidate VALUES(?,?,?,?,?,?)",(k[3],k[0],k[1],k[2],text,"待核"))
            cx.execute(DESKTOP_OBSERVATION_SCHEMA)
            if prior is not None:
                cx.execute("INSERT OR IGNORE INTO desktop_observation VALUES(?,?,?,?,?)",(prior["provider"],prior["thread"],prior["message_id"],k[3],"observed"))
            decided=cx.execute("SELECT decision FROM review_decision WHERE fingerprint=?",(k[3],)).fetchone()
            original=tuple(prior[x] for x in ("provider","thread","message_id")) if prior is not None else k[:3]
            seen_state="revisit_required" if decided is not None and original!=k[:3] else "observed"
            cx.execute("INSERT OR IGNORE INTO desktop_observation VALUES(?,?,?,?,?)",(*k,seen_state))
        if cx.execute("UPDATE desktop_excluded SET state=? WHERE provider=? AND thread=? AND message_id=? AND fingerprint=? AND state='pending'",
                      ("recovered" if recover else "dismissed",*k)).rowcount!=1:
            raise ValueError("EXCLUDED_STALE")


def _approved(cx,known,db_id,identity,fp):
    row,b,obs,hist=_row(cx,known,fp,text=True)
    if (row["decision"]!="approved" or row["exported"]!=0 or not _valid_body(row,obs) or
        not desktop_safe(row["note"]) or not _is_binding(row,b,db_id,identity)):
        raise ValueError("UNSAFE_OR_UNBOUND_EXPORT_CANDIDATE")
    return row,b


def _render(items,db_id):
    from closeout.review import render_reviewed_markdown,validate_candidate_record
    manifest=[]; records=[]; bindings=[]
    for row,b in items:
        fp=row["fingerprint"]; text=row["text"]; provider=row["provider"]; thread=row["thread"]; mid=row["message_id"]
        # All variable text and source components checked in _approved. Only
        # fixed schema literals and structural hashes/timestamps below.
        manifest.append([provider,thread,mid,fp])
        bindings.append([fp,b["binding_sha256"]])
        rec={"id":"cand-"+fp[:16],"created_at":row["decided_at"],"type":"preference","content":text,
             "source":{"path":f"offline://{provider}/{thread}#{mid}","quote":text,"sha256":fp,
                       "capture_id":f"{provider}:{thread}:{mid}"},
             "assertion":"user_explicit","verification":"confirmed","sensitivity":"internal","status":"approved",
             "proposed_target":None,"review_due":None,"decision":row["note"]}
        validate_candidate_record(rec); records.append(rec)
    digest=hashlib.sha256(json.dumps(manifest,separators=(",",":"),ensure_ascii=False).encode("utf-8")).hexdigest()
    md=render_reviewed_markdown([r for r,_ in items],digest)
    data=(json.dumps({"scope":"offline_human_reviewed_only","vault_written":False,"source_sha256":digest,
                      "source_kind":"candidate_manifest","candidates":records},indent=2,ensure_ascii=False)+"\n").encode("utf-8")
    tag=hashlib.sha256(md).hexdigest()[:24]
    names=(f"reviewed-{tag}.md",f"reviewed-{tag}.json")
    hashes=(hashlib.sha256(md).hexdigest(),hashlib.sha256(data).hexdigest())
    descriptor={"db_id":db_id,"binding_manifest":json.dumps(bindings,separators=(",",":")),
                "markdown_name":names[0],"json_name":names[1],"markdown_sha256":hashes[0],"json_sha256":hashes[1]}
    return {"batch_sha256":_digest(descriptor),**descriptor},md,data,bindings


def _reserved(cx,known,db_id,identity):
    rows=cx.execute("SELECT * FROM desktop_export_receipt WHERE state='pending' LIMIT 2").fetchall()
    if len(rows)>1:raise ValueError("MULTIPLE_PENDING_EXPORTS")
    if rows:
        receipt=dict(rows[0])
        if receipt["db_id"]!=db_id or not isinstance(receipt["binding_manifest"],str) or len(receipt["binding_manifest"])>700:
            raise ValueError("INVALID_EXPORT_RECEIPT")
        try:ids=json.loads(receipt["binding_manifest"])
        except (ValueError,TypeError):raise ValueError("INVALID_EXPORT_RECEIPT") from None
        if (not isinstance(ids,list) or not 1<=len(ids)<=5 or
            any(not isinstance(x,list) or len(x)!=2 or not _hash_ok(x[0]) or not _hash_ok(x[1]) for x in ids) or
            len({x[0] for x in ids})!=len(ids)):
            raise ValueError("INVALID_EXPORT_RECEIPT")
        items=[_approved(cx,known,db_id,identity,x[0]) for x in ids]
        desc,md,data,bindings=_render(items,db_id)
        if any(receipt[k]!=v for k,v in desc.items()) or receipt["completed_at"] is not None:
            raise ValueError("PENDING_EXPORT_CHANGED_REVIEW_REQUIRED")
        return desc,md,data,bindings
    rows=cx.execute("SELECT c.fingerprint FROM candidate c JOIN review_decision d ON c.fingerprint=d.fingerprint WHERE d.decision='approved' AND d.exported=0 ORDER BY c.rowid LIMIT 1001").fetchall()
    if len(rows)>1000:raise ValueError("APPROVAL_LIST_BOUND_EXCEEDED")
    bound=[fp for (fp,) in rows if _binding(cx,known,fp) is not None]
    if not bound:
        raise ValueError("UNBOUND_APPROVAL_REVIEW_REQUIRED" if rows else "NO_NEW_APPROVED_CANDIDATES")
    items=[_approved(cx,known,db_id,identity,fp) for fp in bound[:5]]
    desc,md,data,bindings=_render(items,db_id)
    if cx.execute("SELECT 1 FROM desktop_export_receipt WHERE batch_sha256=?",(desc["batch_sha256"],)).fetchone():
        raise ValueError("EXPORT_RECEIPT_ALREADY_EXISTS")
    cx.execute("INSERT INTO desktop_export_receipt VALUES(?,?,?,?,?,?,?,?,?,NULL)",(*desc.values(),"pending",_stamp()))
    return desc,md,data,bindings


def _readback(path,expected):
    s=_regular(path)
    if s.st_size!=len(expected) or path.read_bytes()!=expected:raise ValueError("EXPORT_READBACK_MISMATCH")


def export_desktop_batch(root,db):
    """Reserve exact batch, then verify both no-overwrite exports before marking complete.

    A partial two-file operation retains a pending DB receipt. A retry repeats
    only the same approved batch and accepts only exact already-written bytes.
    """
    from closeout.review import _atomic_write_no_overwrite
    with _transaction(root,db,write=True,init=True) as (cx,_,identity,db_id,known):
        first,_,_,_=_reserved(cx,known,db_id,identity)
    try:
        with _transaction(root,db,write=True,init=True) as (cx,_,identity2,db_id2,known):
            if identity2!=identity or db_id2!=db_id:
                raise ValueError("DB_REPLACED")
            # Nothing else may consume or swap the exact reservation between
            # the reserve transaction and the file-output transaction.
            row=cx.execute("SELECT state FROM desktop_export_receipt WHERE batch_sha256=?",(first["batch_sha256"],)).fetchone()
            if row is None or row["state"]!="pending":raise ValueError("EXPORT_RESERVATION_CHANGED")
            desc,md,data,bindings=_reserved(cx,known,db_id,identity)
            if desc!=first:raise ValueError("EXPORT_RESERVATION_CHANGED")
            out=ensure_within_root(root,"exports",must_exist=False,allow_dir=True)
            out.mkdir(exist_ok=True)
            out=ensure_within_root(root,out,must_exist=True,allow_dir=True)
            _directory_chain(out)
            for name,body in ((desc["markdown_name"],md),(desc["json_name"],data)):
                target=out/name
                if os.path.lexists(target):_readback(target,body)
            md_path,_=_atomic_write_no_overwrite(out,desc["markdown_name"],md)
            json_path,_=_atomic_write_no_overwrite(out,desc["json_name"],data)
            if md_path!=out/desc["markdown_name"] or json_path!=out/desc["json_name"]:
                raise ValueError("EXPORT_LOCATION_MISMATCH")
            _readback(md_path,md);_readback(json_path,data);_directory_chain(out)
            for fp,digest in bindings:
                row,binding=_approved(cx,known,db_id,identity,fp)
                if binding["binding_sha256"]!=digest:raise ValueError("STALE_EXPORT_APPROVAL")
                if cx.execute("UPDATE review_decision SET exported=1 WHERE fingerprint=? AND decision='approved' AND exported=0",(fp,)).rowcount!=1:
                    raise ValueError("STALE_EXPORT_APPROVAL")
            if cx.execute("UPDATE desktop_export_receipt SET state='complete',completed_at=? WHERE batch_sha256=? AND state='pending'",(_stamp(),desc["batch_sha256"])).rowcount!=1:
                raise ValueError("EXPORT_RECEIPT_CHANGED")
            return {"markdown_path":str(md_path),"json_path":str(json_path),"exported_count":len(bindings),
                    "vault_written":False,"status":"complete","receipt_sha256":desc["batch_sha256"],
                    "markdown_sha256":desc["markdown_sha256"],"json_sha256":desc["json_sha256"]}
    except (OSError,ValueError):
        raise ValueError("EXPORT_INCOMPLETE_PENDING_RETRY_SAME_BATCH") from None
