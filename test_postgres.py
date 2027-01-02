"""Synthetic data only; DB integration runs against an explicitly provided test DB."""
import os
import unittest
import uuid
from postgres_store import make_chunks, split_text, vector_literal, PostgresStore
from crawl_job import job_args

def fixture():
    return {"id":"general:1","category":"general","title":"가상 공지",
            "source_url":"https://www.kau.ac.kr/example", "published_at":"2099-01-01",
            "content":"가상 신청기간 안내", "status":"ok","attachments":[
            {"parse_status":"ok","source_url":"https://www.kau.ac.kr/example.pdf",
             "extracted":{"format":"pdf","units":[{"page":1,"text":"가상의 첨부 내용","tables":[{"rows":[["항목","값"]]}]}]}}]}

class PureTests(unittest.TestCase):
    def test_chunks_deterministic(self):
        row=fixture()
        a=make_chunks(row)
        self.assertEqual(a,make_chunks(row))
        self.assertEqual(len(a),2)
        self.assertIn("항목 | 값",a[1][4])
        self.assertEqual(a[1][3],"1")
        row["content"]="변경된 가상 공지"
        b=make_chunks(row)
        self.assertEqual(a[0][0],b[0][0])
        self.assertNotEqual(a[0][5],b[0][5])
        self.assertEqual(a[1],b[1])
    def test_review_body_and_verified_attachment_are_searchable(self):
        row=fixture()
        old=make_chunks(row)
        row["status"]="review_required"
        row["attachments"] += [
            {"parse_status":status,"source_url":"https://www.kau.ac.kr/"+status,
             "extracted":{"units":[{"text":"가상 미검수 내용"}]}}
            for status in ("review_required","failed","privacy_review","unsupported","deferred")]
        self.assertEqual(make_chunks(row),old)
        self.assertNotIn("미검수",str(make_chunks(row)))
        for status in ("privacy_review","failed","unavailable"):
            row["status"]=status
            self.assertEqual(make_chunks(row),[])
    def test_review_parent_privacy_gate(self):
        for key,value in (("title","합격자 발표"),("content","[이메일]"),
                          ("tables",[{"rows":[["학번","성명"]]}]),("table_text","개인정보")):
            row=fixture(); row["status"]="review_required"; row[key]=value
            self.assertEqual(make_chunks(row),[])
    def test_review_attachment_privacy_gate(self):
        row=fixture(); row["status"]="review_required"
        row["attachments"][0]["extracted"]["units"][0]["text"]="학번 성명"
        chunks=make_chunks(row)
        self.assertEqual([c[1] for c in chunks],["notice"])
        self.assertNotIn("학번",str(chunks))
        row=fixture(); row["status"]="review_required"; row["attachments"][0]["filename"]="명단.pdf"
        self.assertEqual([c[1] for c in make_chunks(row)],["notice"])
    def test_split(self):
        self.assertEqual(list(split_text("123456789",5,2)),["12345","45678","789"])
        self.assertEqual(list(split_text("  ")),[])
    def test_vector_validation(self):
        self.assertEqual(vector_literal([1,2]),"[1.0,2.0]")
        for v in ([],[0,0],[float("nan")],[float("inf")]):
            with self.assertRaises(ValueError):vector_literal(v)
    def test_backfill_job(self):
        args=job_args({"DATABASE_URL":"placeholder","CRAWLER_MODE":"backfill","CRAWLER_BATCH_PAGES":"3"})
        self.assertIn("--backfill",args)
        self.assertEqual(args[args.index("--attachment-retry-limit")+1],"2")
        self.assertEqual(args[args.index("--delay")+1],"5")
        self.assertEqual(args[args.index("--batch-pages")+1],"3")
        with self.assertRaises(ValueError):job_args({"DATABASE_URL":"x","CRAWLER_MODE":"unknown"})
        with self.assertRaises(ValueError):job_args({"DATABASE_URL":"x","CRAWLER_MODE":"backfill","CRAWLER_SINCE":"2020-01-01"})
    def test_job(self):
        with self.assertRaises(ValueError):job_args({})
        args=job_args({"DATABASE_URL":"placeholder","CRAWLER_PAGES":"3","CRAWLER_SINCE":"2099-01-01"})
        self.assertIn("--no-export",args)
        self.assertIn("postgres",args)
        self.assertIn("3",args)
        self.assertNotIn("placeholder",args)

@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"),"isolated pgvector test database not configured")
class DatabaseTests(unittest.TestCase):
    def setUp(self):
        # Separate unique namespace; never use DATABASE_URL in tests.
        self.source="test-"+uuid.uuid4().hex
        self.db=PostgresStore(os.environ["TEST_DATABASE_URL"],self.source)
    def tearDown(self):
        for table in ("notices","files","failures","runs","detail_checks","backfill_progress","backfill_pages","attachment_attempts","chunk_refresh_progress"):
            self.db.db.execute(f"DELETE FROM crawl.{table} WHERE source_id=%s",(self.source,))
        self.db.close()
    def test_store_embedding_and_invalidation(self):
        row=fixture()
        self.assertTrue(self.db.save(row))
        updated=row["updated_at"]
        self.assertFalse(self.db.save(row))
        self.assertEqual(updated,row["updated_at"])
        chunks=[c for c in self.db.pending_chunks("test-model",3) if c[0]==self.source]
        self.assertEqual(len(chunks),2)
        for source,nid,cid,h,_ in chunks:
            self.assertTrue(self.db.put_embedding(source,nid,cid,h,"test-model",[1,0,0]))
        self.assertEqual(len([r for r in self.db.search("test-model",[1,0,0]) if r[0]==self.source]),2)
        self.assertFalse(self.db.put_embedding(*chunks[0][:3],"wrong","test-model",[1,0,0]))
        row["content"]="변경된 가상 공지"
        self.assertTrue(self.db.save(row))
        self.assertEqual(len([c for c in self.db.pending_chunks("test-model",3) if c[0]==self.source]),1)
        row["status"]="privacy_review"
        self.db.save(row)
        self.assertEqual([r for r in self.db.search("test-model",[1,0,0]) if r[0]==self.source],[])
    def test_backfill_resume_and_stable_second_pass(self):
        self.assertEqual(self.db.backfill_state("general"),(1,1,False,False))
        self.db.checkpoint_page("general",1,"hash1")
        self.db.close()
        self.db=PostgresStore(os.environ["TEST_DATABASE_URL"],self.source)
        self.assertEqual(self.db.backfill_state("general"),(2,1,False,False))
        self.assertFalse(self.db.finish_backfill_pass("general",2))
        self.db.checkpoint_page("general",1,"shifted")
        self.assertFalse(self.db.finish_backfill_pass("general",2))
        self.assertEqual(self.db.backfill_state("general"),(1,3,False,False))
        self.db.checkpoint_page("general",1,"shifted")
        self.assertTrue(self.db.finish_backfill_pass("general",2))
        self.assertTrue(self.db.backfill_state("general")[3])
        self.assertEqual(self.db.backfill_state("academic"),(1,1,False,False))
    def test_backfill_force_verify_prevents_false_completion(self):
        self.db.checkpoint_page("academic",1,"original")
        self.assertFalse(self.db.finish_backfill_pass("academic",2))
        self.db.checkpoint_page("academic",1,"original")
        self.assertFalse(self.db.finish_backfill_pass("academic",2,force_verify=True))
        self.assertEqual(self.db.backfill_state("academic"),(1,3,False,False))
        self.db.checkpoint_page("academic",1,"updated")
        self.assertFalse(self.db.finish_backfill_pass("academic",2))
        self.db.checkpoint_page("academic",1,"updated")
        self.assertTrue(self.db.finish_backfill_pass("academic",2))
    def test_detail_check_and_audit(self):
        row=fixture()
        self.db.save(row)
        self.db.record_detail(row["id"],"list-v1",{"etag":"etag-v1"})
        self.assertEqual(self.db.detail_check(row["id"])[:3],("list-v1","etag-v1",None))
        self.db.record_detail(row["id"],None,{"etag":"etag-v2"})
        self.assertEqual(self.db.detail_check(row["id"])[:3],("list-v1","etag-v2",None))
        self.db.db.execute("UPDATE crawl.detail_checks SET checked_at=now()-interval '2 days' WHERE source_id=%s",(self.source,))
        self.assertEqual(self.db.audit_notices(2,1440,["general"]),[row["id"]])
        self.assertEqual(self.db.audit_notices(2,1440,["academic"]),[])
    def test_attachment_queue_is_targeted_and_capped(self):
        from parsers import ATTACHMENT_REVISION
        row=fixture()
        row["attachments"][0]["filename"]="existing.pdf"
        base="https://www.kau.ac.kr/"
        row["attachments"] += [
            {"filename":"retry.pdf","source_url":base+"retry.pdf","parse_status":"failed"},
            {"filename":"sheet.xlsx","source_url":base+"sheet.xlsx","parse_status":"unsupported"},
            {"filename":"old.hwp","source_url":base+"old.hwp","parse_status":"review_required"},
            {"filename":"new.png","source_url":base+"new.png","parse_status":"review_required","attachment_revision":ATTACHMENT_REVISION},
            {"filename":"private.pdf","source_url":base+"private.pdf","parse_status":"privacy_review"},
            {"filename":"other.exe","source_url":base+"other.exe","parse_status":"unsupported"}]
        row["status"]="review_required"; self.db.save(row)
        self.db.checkpoint_page("general",1,"synthetic")
        candidates=self.db.attachment_candidates(10,["general"])
        self.assertEqual({url for _,url in candidates},{base+"retry.pdf",base+"sheet.xlsx",base+"old.hwp"})
        self.assertEqual(len(self.db.attachment_candidates(1,["general"])),1)
        self.db.record_attachment_attempt(row["id"],base+"retry.pdf","failed")
        self.assertNotIn((row["id"],base+"retry.pdf"),self.db.attachment_candidates(10,["general"]))
        self.db.db.execute("UPDATE crawl.attachment_attempts SET last_attempt=now()-interval '2 days' WHERE source_id=%s",(self.source,))
        self.assertIn((row["id"],base+"retry.pdf"),self.db.attachment_candidates(10,["general"]))
        for _ in range(2): self.db.record_attachment_attempt(row["id"],base+"retry.pdf","failed")
        self.db.db.execute("UPDATE crawl.attachment_attempts SET last_attempt=now()-interval '2 days' WHERE source_id=%s",(self.source,))
        self.assertNotIn((row["id"],base+"retry.pdf"),self.db.attachment_candidates(10,["general"]))
        self.assertEqual(self.db.backfill_state("general"),(2,1,False,False))
    def test_revision_five_keeps_reviewed_files_and_targets_new_docx(self):
        row=fixture(); base="https://www.kau.ac.kr/"
        row["status"]="review_required"
        row["attachments"] += [
            {"filename":"review.pdf","source_url":base+"review.pdf","parse_status":"review_required","attachment_revision":"4"},
            {"filename":"word.docx","source_url":base+"word.docx","parse_status":"unsupported","attachment_revision":"4"},
            {"filename":"broken.hwp","source_url":base+"broken.hwp","parse_status":"failed","attachment_revision":"4","error":"INVALID_OLE_SIGNATURE"}]
        self.db.save(row)
        self.db.checkpoint_page("general",1,"existing")
        self.assertEqual({url for _,url in self.db.attachment_candidates(10,["general"])},
                         {base+"word.docx",base+"broken.hwp"})
        self.assertEqual(self.db.page_signature("general",1),"existing")
    def test_review_recovery_error_retries_with_cooldown_and_cap(self):
        from parsers import ATTACHMENT_REVISION
        row=fixture(); row["status"]="review_required"; url="https://www.kau.ac.kr/review.pdf"
        row["attachments"].append({"filename":"review.pdf","source_url":url,"parse_status":"review_required",
            "attachment_revision":ATTACHMENT_REVISION,"recovery_error":"HTML_RESPONSE","extracted":{"text":"가상"}})
        self.db.save(row); self.db.checkpoint_page("general",1,"existing")
        candidate=(row["id"],url)
        for _ in range(3):
            self.assertIn(candidate,self.db.attachment_candidates(10,["general"]))
            self.db.record_attachment_attempt(*candidate,"failed")
            self.assertNotIn(candidate,self.db.attachment_candidates(10,["general"]))
            self.db.db.execute("UPDATE crawl.attachment_attempts SET last_attempt=now()-interval '2 days' WHERE source_id=%s",(self.source,))
        self.assertNotIn(candidate,self.db.attachment_candidates(10,["general"]))
        self.assertEqual(self.db.page_signature("general",1),"existing")
    def test_legacy_refresh_resume_without_modifying_existing_rows(self):
        row=fixture(); row["status"]="review_required"
        row["attachments"].append({"parse_status":"failed","source_url":"https://www.kau.ac.kr/bad.pdf"})
        self.db.save(row)
        original=self.db.get(row["id"])
        # Simulate a legacy review notice without derived chunks.
        self.db.db.execute("DELETE FROM crawl.chunks WHERE source_id=%s AND notice_id=%s",(self.source,row["id"]))
        safe=fixture(); safe["id"]="general:2"; self.db.save(safe)
        existing=self.db.pending_chunks("test-model",3)
        existing=[c for c in existing if c[0]==self.source and c[1]==safe["id"]][0]
        self.assertTrue(self.db.put_embedding(*existing[:4],"test-model",[1,0,0]))
        unsafe=fixture(); unsafe["id"]="general:3"; unsafe["status"]="review_required"; unsafe["title"]="합격자 발표"
        self.db.save(unsafe)
        self.db.checkpoint_page("general",1,"existing-checkpoint")
        before=self.db.backfill_state("general")
        first=self.db.refresh_review_chunks(limit=1)
        self.assertEqual(first,{"scanned":1,"chunks_added":2,"done":False})
        self.db.close()
        self.db=PostgresStore(os.environ["TEST_DATABASE_URL"],self.source)
        second=self.db.refresh_review_chunks(limit=5)
        self.assertEqual(second,{"scanned":1,"chunks_added":0,"done":True})
        self.assertEqual(self.db.refresh_review_chunks(),{"scanned":0,"chunks_added":0,"done":True})
        self.assertEqual(self.db.get(row["id"]),original)
        self.assertEqual(self.db.backfill_state("general"),before)
        self.assertEqual(self.db.page_signature("general",1),"existing-checkpoint")
        self.assertEqual(self.db.db.execute("SELECT count(*) FROM crawl.embeddings WHERE source_id=%s",(self.source,)).fetchone()[0],1)
        self.assertEqual(self.db.db.execute("SELECT count(*) FROM crawl.chunks WHERE source_id=%s AND notice_id=%s",(self.source,unsafe["id"])).fetchone()[0],0)
    def test_inventory_counts_aggregate_without_checkpoint_change(self):
        row=fixture()
        row["attachments"][0]["extracted"]["text"]="가상 첨부 내용"
        row["attachments"] += [{"source_url":"https://www.kau.ac.kr/file.hwp","parse_status":"failed"},
            {"source_url":"https://www.kau.ac.kr/file.xlsx","parse_status":"review_required","extracted":{"text":"가상 일정"}}]
        row["status"]="review_required"
        self.db.save(row)
        self.db.checkpoint_page("general",1,"synthetic")
        before=self.db.backfill_state("general")
        counts=self.db.inventory_counts()
        self.assertEqual(counts["notices"]["general"]["total"],1)
        self.assertEqual(counts["attachments"]["general"]["total"],3)
        self.assertEqual(counts["attachments"]["general"]["ok_with_text"],1)
        self.assertEqual(counts["attachments"]["general"]["review_with_text"],1)
        self.assertEqual(counts["attachments"]["general"]["failed"],1)
        self.assertEqual(counts["notices"]["academic"]["total"],0)
        self.assertEqual(counts["notices_with_chunks"]["general"],1)
        self.assertEqual(counts["notices_with_body_chunks"]["general"],1)
        self.assertEqual(counts["review_notices_with_chunks"]["general"],1)
        self.assertEqual(self.db.backfill_state("general"),before)
    def test_legacy_attachment_failure_retired_before_save(self):
        row=fixture(); row["attachments"][0]["parse_status"]="failed"
        self.db.save(row)
        self.db.fail(row["id"],RuntimeError("synthetic"))
        self.db.db.execute("""UPDATE crawl.failures f SET last_attempt=n.collected_at
            FROM crawl.notices n WHERE f.source_id=n.source_id AND f.key=n.notice_id
            AND f.source_id=%s""",(self.source,))
        self.assertEqual(self.db.pending_notices(5),[])
        # Targeted save advances collected_at: legacy failure must not reappear.
        self.db.save(row)
        self.assertFalse(self.db.needs_retry(row["id"]))
        self.assertEqual(self.db.pending_notices(5),[])
        # Unrelated genuine failure remains.
        self.db.fail(row["id"],ValueError("synthetic"))
        self.assertTrue(self.db.needs_retry(row["id"]))
    def test_lock_and_run(self):
        with self.assertRaises(RuntimeError):PostgresStore(os.environ["TEST_DATABASE_URL"],self.source)
        rid=self.db.start_run()
        self.db.finish_run(rid,{"requests":0},True)
        self.assertEqual(self.db.db.execute("SELECT status FROM crawl.runs WHERE run_id=%s",(rid,)).fetchone()[0],"ok")
        partial=self.db.start_run()
        self.db.finish_run(partial,{"outcome":"partial","attachment_failures":5},False)
        self.assertEqual(self.db.db.execute("SELECT status FROM crawl.runs WHERE run_id=%s",(partial,)).fetchone()[0],"partial")
        self.db.fail("general:1",RuntimeError("synthetic"))
        self.assertEqual(self.db.pending_notices(5),["general:1"])
        self.db.clearfailure("general:1")
        self.assertEqual(self.db.pending_notices(5),[])

if __name__=="__main__":unittest.main()


