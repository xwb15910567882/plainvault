"""Exact desktop SQLite schema allowlist; schema checked in the active transaction.

Only known historical core DDL and opt-in additive tables are allowed. No views,
triggers, virtual tables, extra columns, or user-defined indexes accepted.
"""
from __future__ import annotations
import re
import sqlite3
from closeout import store

REVIEW_DDL = """
CREATE TABLE IF NOT EXISTS desktop_review_meta(
 id INTEGER PRIMARY KEY CHECK(id=1), db_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS desktop_review_binding(
 fingerprint TEXT PRIMARY KEY, db_id TEXT NOT NULL, file_identity TEXT NOT NULL, provider TEXT NOT NULL,
 thread TEXT NOT NULL, message_id TEXT NOT NULL, candidate_status TEXT NOT NULL,
 decision TEXT NOT NULL, note_sha256 TEXT NOT NULL, decided_at TEXT NOT NULL,
 binding_sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS desktop_review_history(
 id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL, decision TEXT NOT NULL,
 note_sha256 TEXT NOT NULL, decided_at TEXT NOT NULL, archived_at TEXT NOT NULL,
 binding_sha256 TEXT, observation_sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS desktop_export_receipt(
 batch_sha256 TEXT PRIMARY KEY, db_id TEXT NOT NULL, binding_manifest TEXT NOT NULL,
 markdown_name TEXT NOT NULL, json_name TEXT NOT NULL,
 markdown_sha256 TEXT NOT NULL, json_sha256 TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('pending','complete')),
 created_at TEXT NOT NULL, completed_at TEXT
);
"""

# Earlier core _open() also created the decision table without a foreign key.
# Recognize this exact legacy shape; never copy or silently reinterpret approval.
LEGACY_REVIEW_DDL = """
CREATE TABLE IF NOT EXISTS review_decision(
 fingerprint TEXT PRIMARY KEY,
 decision TEXT NOT NULL CHECK(decision IN ('approved','rejected','needs_source')),
 note TEXT NOT NULL, decided_at TEXT NOT NULL, exported INTEGER NOT NULL DEFAULT 0
);
"""


def statements(ddl):
    return [s.strip() for s in ddl.split(";") if s.strip()]


def _canonical(sql):
    if not isinstance(sql,str):
        return None
    # Keep quoted string contents exact (e.g., CHECK state strings).
    parts=re.split(r"('(?:''|[^'])*'|\"(?:\"\"|[^\"])*\")",sql.strip().rstrip(";"))
    key="".join(x if i%2 else re.sub(r"\s+","",x).casefold() for i,x in enumerate(parts))
    return key.replace("createtableifnotexists","createtable",1)


def _allowed():
    groups=(store.SCHEMA,store.EXCLUDED_SCHEMA,LEGACY_REVIEW_DDL,REVIEW_DDL,
            store.DESKTOP_PREFIX_SCHEMA,store.DESKTOP_OBSERVATION_SCHEMA,
            store.DESKTOP_RECOVERY_SCHEMA)
    allowed={}
    for ddl in groups:
        for statement in statements(ddl):
            name=re.match(r"(?is)CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+(\w+)\s*\(",statement).group(1)
            allowed.setdefault(name,set()).add(_canonical(statement))
    return allowed


def tables(cx):
    try:
        rows=cx.execute("SELECT type,name,tbl_name,sql FROM sqlite_master").fetchall()
        allowed=_allowed()
        found=set()
        for kind,name,table,sql in rows:
            if kind=="table":
                if name!=table or name not in allowed or _canonical(sql) not in allowed[name]:
                    raise ValueError("UNEXPECTED_DB_SCHEMA")
                found.add(name)
            elif (kind!="index" or sql is not None or table not in allowed or
                  not re.fullmatch(r"sqlite_autoindex_"+re.escape(table)+r"_\d+",name)):
                raise ValueError("UNEXPECTED_DB_SCHEMA")
        if not {"bookmark","candidate","receipt"}<=found:
            raise ValueError("UNEXPECTED_DB_SCHEMA")
        return found
    except sqlite3.DatabaseError:
        raise ValueError("UNEXPECTED_DB_SCHEMA") from None


def prepare(cx):
    known=tables(cx)
    if "review_decision" not in known:
        cx.execute(statements(LEGACY_REVIEW_DDL)[0])
    for statement in statements(REVIEW_DDL):
        cx.execute(statement)
    return tables(cx)
