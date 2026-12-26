"""V1.3.1 desktop review security regressions, synthetic isolated fixtures only."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from closeout.store import process_incremental, pending
from closeout import review as core_review
from extras import desktop_review as dr


class ReviewV131Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("PLAINVAULT_TEST_ROOT",str(Path.cwd().parent)))
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)/"isolated"
        self.root.mkdir()
        self.db = self.root/"review.sqlite"
        self.thread = "12345678-1234-1234-1234-123456789abc"

    def create(self, text="长期喜欢中文", mid="b", desktop=False):
        process_incremental(self.db,"codex",self.thread,[("a","收工"),(mid,text)],
                            lambda xs:["待核"]*len(xs),allowed_root=self.root,capture_excluded=True,
                            desktop_mode=desktop,initial_anchor="a" if desktop else None)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def sql(self, statement, params=(), *, fetch=False):
        with contextlib.closing(sqlite3.connect(self.db)) as cx,cx:
            cur=cx.execute(statement,params)
            return cur.fetchall() if fetch else None

    def inspect(self,fp):
        self.assertTrue(hasattr(dr,"list_review_rows"),"new review list not implemented")
        row=next(r for r in dr.list_review_rows(self.root,self.db) if r["fingerprint"]==fp)
        return dr.inspect_review_row(self.root,self.db,fp,expected=row)

    def decide(self,fp,decision):
        record,ticket=self.inspect(fp)
        dr.decide_batch(self.root,self.db,[(fp,decision)],{fp:ticket})
        return ticket

    def test_old_database_path_preserved_and_ambiguous_choice_rejected(self):
        self.create()
        self.assertTrue(hasattr(dr,"select_review_db"),"DB selection not implemented")
        self.assertEqual(dr.select_review_db(self.root),self.db)
        self.assertFalse((self.root/"desktop-review.sqlite").exists())
        other=self.root/"desktop-review.sqlite"
        shutil.copyfile(self.db,other)
        with self.assertRaises(ValueError):
            dr.select_review_db(self.root)
        self.assertEqual(dr.select_review_db(self.root,selected=self.db),self.db)

    def test_fingerprint_only_approval_forbidden(self):
        fp=self.create()
        with self.assertRaises(ValueError):
            dr.decide_batch(self.root,self.db,[(fp,"approved")],{fp})
        self.assertEqual(self.sql("SELECT COUNT(*) FROM review_decision",fetch=True),[(0,)])

    def test_after_inspection_source_or_state_change_blocks_batch(self):
        fp=self.create()
        record,ticket=self.inspect(fp)
        self.assertEqual(record["text"],"长期喜欢中文")
        self.sql("UPDATE candidate SET message_id='changed' WHERE fingerprint=?",(fp,))
        with self.assertRaises(ValueError):
            dr.decide_batch(self.root,self.db,[(fp,"approved")],{fp:ticket})
        self.assertEqual(self.sql("SELECT COUNT(*) FROM review_decision",fetch=True),[(0,)])

    def test_changed_since_listing_cannot_be_silently_inspected(self):
        fp=self.create()
        self.assertTrue(hasattr(dr,"list_review_rows"),"new review list not implemented")
        row=dr.list_review_rows(self.root,self.db)[0]
        self.sql("UPDATE candidate SET thread='different' WHERE fingerprint=?",(fp,))
        with self.assertRaises(ValueError):
            dr.inspect_review_row(self.root,self.db,fp,expected=row)

    def test_file_replacement_with_same_rows_between_inspect_and_commit(self):
        fp=self.create()
        _,ticket=self.inspect(fp)
        replacement=self.root/"replacement.sqlite"
        shutil.copyfile(self.db,replacement)
        os.replace(replacement,self.db)
        with self.assertRaises(ValueError):
            dr.decide_batch(self.root,self.db,[(fp,"approved")],{fp:ticket})

    def test_expected_schema_rechecked_before_writes(self):
        fp=self.create()
        _,ticket=self.inspect(fp)
        self.sql("ALTER TABLE candidate ADD COLUMN rogue TEXT")
        with self.assertRaises(ValueError):
            dr.decide_batch(self.root,self.db,[(fp,"approved")],{fp:ticket})

    def test_trigger_schema_rejected(self):
        fp=self.create()
        self.sql("CREATE TRIGGER evil AFTER INSERT ON review_decision BEGIN UPDATE review_decision SET decision='approved'; END")
        with self.assertRaises(ValueError):
            dr._db(self.root,self.db)

    def test_source_and_unsafe_original_not_displayed_or_approved(self):
        fp=self.create()
        secret="sk-FAKE_ONLY_1234567890"
        self.sql("UPDATE candidate SET thread=? WHERE fingerprint=?",(secret,fp))
        self.assertTrue(hasattr(dr,"list_review_rows"),"new review list not implemented")
        row=dr.list_review_rows(self.root,self.db)[0]
        self.assertNotIn(secret,repr(row))
        rec,ticket=dr.inspect_review_row(self.root,self.db,fp,expected=row)
        self.assertNotIn(secret,repr(rec))
        self.assertNotEqual(rec["text"],"长期喜欢中文")
        with self.assertRaises(ValueError):
            dr.decide_batch(self.root,self.db,[(fp,"approved")],{fp:ticket})

    def test_private_or_length_exclusion_never_displays_raw_and_selector_exact_source(self):
        rows=[("a","收工"),("b","密码: FAKE_ONLY"),("c","中"*3001),("d","长期阅读英语")]
        process_incremental(self.db,"codex",self.thread,rows,lambda xs:[None]*len(xs),
                            allowed_root=self.root,capture_excluded=True)
        ptrs=dr.list_excluded(self.root,self.db)
        byreason={p["reason"]:p for p in ptrs}
        for reason in ("privacy","length"):
            p=byreason[reason]
            shown=dr.inspect_excluded(p,rows,source_provider="codex",source_thread=self.thread)
            self.assertNotIn("FAKE_ONLY",shown)
            self.assertLess(len(shown),100)
            with self.assertRaises(ValueError):
                dr.resolve_excluded(self.root,self.db,p,rows,recover=True,source_provider="codex",source_thread=self.thread)
        safe=byreason["selector"]
        with self.assertRaises(ValueError):
            dr.resolve_excluded(self.root,self.db,safe,rows,recover=True,source_provider="agy",source_thread=self.thread)
        dr.resolve_excluded(self.root,self.db,safe,rows,recover=True,source_provider="codex",source_thread=self.thread)
        self.assertEqual(len(pending(self.db,allowed_root=self.root)),1)

    def test_approval_source_binding_and_note_checked_at_export(self):
        for where,update in (
            ("source","UPDATE candidate SET message_id='changed'"),
            ("note","UPDATE review_decision SET note='密码: FAKE_ONLY'"),
        ):
            with self.subTest(where=where):
                if self.db.exists():
                    self.db.unlink()
                fp=self.create()
                self.decide(fp,"approved")
                self.sql(update)
                with self.assertRaises(ValueError):
                    dr.export_desktop_batch(self.root,self.db)
                self.assertEqual(self.sql("SELECT exported FROM review_decision",fetch=True),[(0,)])
                self.assertFalse(list((self.root/"exports").glob("reviewed-*")))

    def test_legacy_approval_requires_explicit_new_review_no_exported_revival(self):
        fp=self.create()
        self.sql("INSERT INTO review_decision VALUES(?,?,?,?,0)",(fp,"approved","legacy note","2026-12-26T12:00:00+00:00"))
        with self.assertRaises(ValueError):
            dr.export_desktop_batch(self.root,self.db)
        rec,ticket=self.inspect(fp)
        self.assertEqual(rec["review_state"],"legacy_unbound")
        dr.reopen_review(self.root,self.db,ticket)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM desktop_review_history",fetch=True),[(1,)])
        self.decide(fp,"approved")
        result=dr.export_desktop_batch(self.root,self.db)
        self.assertEqual(result["exported_count"],1)
        self.assertEqual(dr.list_review_rows(self.root,self.db),[])
        with self.assertRaises(ValueError):
            dr.reopen_review(self.root,self.db,ticket)

    def test_needs_source_explicit_reopen_then_fresh_inspection(self):
        fp=self.create()
        old=self.decide(fp,"needs_source")
        rec,ticket=self.inspect(fp)
        self.assertEqual(rec["review_state"],"needs_source")
        # Cannot approve directly while the old decision remains.
        with self.assertRaises(ValueError):
            dr.decide_batch(self.root,self.db,[(fp,"approved")],{fp:ticket})
        dr.reopen_review(self.root,self.db,ticket)
        with self.assertRaises(ValueError):
            dr.decide_batch(self.root,self.db,[(fp,"approved")],{fp:old})
        self.decide(fp,"approved")
        self.assertEqual(self.sql("SELECT COUNT(*) FROM desktop_review_history",fetch=True),[(1,)])

    def test_partial_dual_export_is_pending_then_retries_exact_batch(self):
        fp=self.create()
        self.decide(fp,"approved")
        real=core_review._atomic_write_no_overwrite
        def fail_json(out,n,data):
            if n.endswith(".json"):raise OSError("fixture second write failure")
            return real(out,n,data)
        with patch.object(core_review,"_atomic_write_no_overwrite",side_effect=fail_json):
            with self.assertRaises(ValueError):
                dr.export_desktop_batch(self.root,self.db)
        self.assertEqual(self.sql("SELECT exported FROM review_decision",fetch=True),[(0,)])
        self.assertEqual(self.sql("SELECT state FROM desktop_export_receipt",fetch=True),[("pending",)])
        md=list((self.root/"exports").glob("reviewed-*.md")); self.assertEqual(len(md),1)
        original=md[0].read_bytes()
        r=dr.export_desktop_batch(self.root,self.db)
        self.assertEqual(r["exported_count"],1)
        self.assertEqual(Path(r["markdown_path"]).read_bytes(),original)
        self.assertEqual(self.sql("SELECT state FROM desktop_export_receipt",fetch=True),[("complete",)])
        self.assertEqual(self.sql("SELECT exported FROM review_decision",fetch=True),[(1,)])
        self.assertEqual(len(list((self.root/"exports").glob("reviewed-*"))),2)

    def test_unc_rejected_lexically_before_any_lstat(self):
        for value,sources in ((r"\\invalid.invalid\share\work",()),(self.root,(r"\\invalid.invalid\share\sessions",))):
            with patch.object(Path,"lstat",side_effect=AssertionError("UNC filesystem was probed")):
                with self.assertRaises(ValueError):
                    dr.isolated_work_root(value,sources)

    def test_existing_observation_must_match_canonical_before_new_approval(self):
        fp=self.create(desktop=True)
        self.sql("UPDATE candidate SET thread='changed-valid-thread' WHERE fingerprint=?",(fp,))
        rec,ticket=self.inspect(fp)
        self.assertFalse(rec["safe"])
        self.assertNotEqual(rec["text"],"长期喜欢中文")
        with self.assertRaises(ValueError):
            dr.decide_batch(self.root,self.db,[(fp,"approved")],{fp:ticket})
        dr.decide_batch(self.root,self.db,[(fp,"rejected")],{fp:ticket})

    def test_rejected_can_reopen_only_after_new_distinct_observation(self):
        fp=self.create(desktop=True)
        self.decide(fp,"rejected")
        self.assertEqual(dr.list_review_rows(self.root,self.db),[])
        other="session-44444444"
        process_incremental(self.db,"dsh",other,[("0","收工"),("1","长期喜欢中文")],
                           lambda xs:["待核"]*len(xs),allowed_root=self.root,capture_excluded=True,
                           desktop_mode=True,initial_anchor="0")
        rec,ticket=self.inspect(fp)
        self.assertEqual(rec["review_state"],"revisit_rejected")
        self.assertEqual(rec["new_observation_count"],1)
        with self.assertRaises(ValueError):
            dr.decide_batch(self.root,self.db,[(fp,"approved")],{fp:ticket})
        dr.reopen_review(self.root,self.db,ticket)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM desktop_observation WHERE state='revisit_required'",fetch=True),[(0,)])
        self.assertEqual(self.sql("SELECT thread,message_id FROM candidate",fetch=True),[(self.thread,"b")])
        self.decide(fp,"rejected")
        process_incremental(self.db,"dsh",other,[("0","收工"),("1","长期喜欢中文")],
                           lambda xs:["待核"]*len(xs),allowed_root=self.root,capture_excluded=True,desktop_mode=True)
        self.assertEqual(dr.list_review_rows(self.root,self.db),[])

    def test_approved_database_copy_replacement_cannot_export(self):
        fp=self.create()
        self.decide(fp,"approved")
        replacement=self.root/"replacement.sqlite"
        shutil.copyfile(self.db,replacement)
        os.replace(replacement,self.db)
        with self.assertRaises(ValueError):
            dr.export_desktop_batch(self.root,self.db)

    def test_unsafe_source_rejection_does_not_copy_sensitive_identifier(self):
        fp=self.create()
        secret="sk-FAKE_ONLY_1234567890"
        self.sql("UPDATE candidate SET thread=? WHERE fingerprint=?",(secret,fp))
        rec,ticket=self.inspect(fp)
        self.assertFalse(rec["safe"])
        dr.decide_batch(self.root,self.db,[(fp,"rejected")],{fp:ticket})
        binding=self.sql("SELECT provider,thread,message_id FROM desktop_review_binding",fetch=True)
        self.assertNotIn(secret,repr(binding))

    def test_legacy_codex_line_candidate_cannot_be_approved_even_after_reopen(self):
        fp=self.create(mid="line:2",desktop=True)
        rec,ticket=self.inspect(fp)
        self.assertFalse(rec["safe"])
        self.assertFalse(rec["source_safe"])
        self.assertNotEqual(rec["text"],"长期喜欢中文")
        with self.assertRaises(ValueError):
            dr.decide_batch(self.root,self.db,[(fp,"approved")],{fp:ticket})
        dr.decide_batch(self.root,self.db,[(fp,"needs_source")],{fp:ticket})
        _,deferred=self.inspect(fp)
        dr.reopen_review(self.root,self.db,deferred)
        rec,ticket=self.inspect(fp)
        self.assertFalse(rec["safe"])
        with self.assertRaises(ValueError):
            dr.decide_batch(self.root,self.db,[(fp,"approved")],{fp:ticket})
        dr.decide_batch(self.root,self.db,[(fp,"rejected")],{fp:ticket})
        self.assertEqual(self.sql("SELECT message_id FROM candidate",fetch=True),[("line:2",)])
        self.assertEqual(self.sql("SELECT decision FROM desktop_review_history",fetch=True),[("needs_source",)])

    def test_legacy_codex_line_preexisting_bound_approval_cannot_export(self):
        fp=self.create(mid="line:2")
        _,ticket=self.inspect(fp)
        stamp="2026-12-26T12:00:00+00:00"
        # Reproduce persisted approval as it was before the native pairing gate.
        # Do not use the current validation routine to create the historical binding.
        binding={"fingerprint":fp,"db_id":ticket.db_id,"file_identity":ticket.db_identity,
                 "provider":"codex","thread":self.thread,"message_id":"line:2",
                 "candidate_status":"待核","decision":"approved","note_sha256":dr._fp(dr.NOTE),"decided_at":stamp}
        self.sql("INSERT INTO review_decision VALUES(?,?,?,?,0)",(fp,"approved",dr.NOTE,stamp))
        self.sql("INSERT INTO desktop_review_binding VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                 (*binding.values(),dr._digest(binding)))
        with self.assertRaisesRegex(ValueError,"UNSAFE_OR_UNBOUND_EXPORT_CANDIDATE"):
            dr.export_desktop_batch(self.root,self.db)
        self.assertEqual(self.sql("SELECT decision,exported FROM review_decision",fetch=True),[("approved",0)])
        self.assertEqual(self.sql("SELECT message_id FROM desktop_review_binding",fetch=True),[("line:2",)])
        self.assertFalse(list((self.root/"exports").glob("reviewed-*")))

    def test_native_codex_msg_candidate_can_still_be_approved_and_exported(self):
        fp=self.create(mid="msg:2",desktop=True)
        rec,ticket=self.inspect(fp)
        self.assertTrue(rec["safe"])
        dr.decide_batch(self.root,self.db,[(fp,"approved")],{fp:ticket})
        result=dr.export_desktop_batch(self.root,self.db)
        self.assertEqual(result["exported_count"],1)
        self.assertEqual(self.sql("SELECT message_id FROM candidate",fetch=True),[("msg:2",)])

    def test_legacy_codex_line_exclusion_retained_but_cannot_recover(self):
        rows=[("line:1","收工"),("line:2","长期阅读英语")]
        process_incremental(self.db,"codex",self.thread,rows,lambda xs:[None]*len(xs),
                            allowed_root=self.root,capture_excluded=True)
        pointer=next(p for p in dr.list_excluded(self.root,self.db) if p["reason"]=="selector")
        self.assertEqual(pointer["message_id"],"line:2")
        self.assertEqual(dr.inspect_excluded(pointer,rows,source_provider="codex",source_thread=self.thread),dr.HIDDEN)
        with self.assertRaises(ValueError):
            dr.resolve_excluded(self.root,self.db,pointer,rows,recover=True,source_provider="codex",source_thread=self.thread)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM candidate",fetch=True),[(0,)])
        self.assertEqual(self.sql("SELECT state FROM desktop_excluded WHERE message_id='line:2'",fetch=True),[("pending",)])


if __name__=="__main__":
    unittest.main()
