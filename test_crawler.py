import io,json,tempfile,unittest,zipfile
from pathlib import Path
from unittest.mock import Mock, patch
from crawler import parse_list,parse_detail,Store,attachment,valid_url,canonical,Fetcher,HTTPError,ingest,list_hash,run_backfill,run_outcome
from parsers import extract,safe_text,records,paragraph_text,MAX_BYTES,hwp_tables
import struct
LIST = '''<div id="sub_article"><table class="table_board"><tbody>
<tr><td>1</td><td class="tit"><a href="../kaulife/notice.php?code=s1101&amp;page=&amp;mode=read&amp;seq=10001">테스트 프로그램 신청 안내<ul class="post_info"><li class="writer">테스트부서</li><li class="date">2027-01-01</li></ul></a></td><td>테스트부서</td><td>2027-01-01</td><td>1</td><td><img alt="첨부파일 있음"></td></tr></tbody></table></div>'''
DETAIL = '''<div id="sub_article"><div class="view"><div class="view_header"><ul class="view_info"><li class="attatch"><span>첨부</span><a href="../upfile/2099/01/01/example.hwp" download="테스트 안내.hwp">첨부</a></li></ul></div><div class="view_conts"><p>신청 안내</p><p>첨부파일 참고</p><table><tr><td>납부</td><td>12/23</td></tr></table><script>ignore</script></div></div></div>'''
def hwpx_fixture():
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,"w") as z:
        z.writestr("Contents/section0.xml",'''<hs:sec xmlns:hs="urn:sec" xmlns:hp="urn:hp"><hp:p><hp:run><hp:t>2027년 신청 안내</hp:t><hp:tbl><hp:tr><hp:tc><hp:cellAddr rowAddr="0" colAddr="0"/><hp:cellSpan rowSpan="1" colSpan="1"/><hp:subList><hp:p><hp:run><hp:t>신청 기간</hp:t></hp:run></hp:p></hp:subList></hp:tc><hp:tc><hp:cellAddr rowAddr="0" colAddr="1"/><hp:subList><hp:p><hp:run><hp:t>1월 10일</hp:t></hp:run></hp:p></hp:subList></hp:tc></hp:tr></hp:tbl><hp:t>신청서 제출</hp:t></hp:run></hp:p></hs:sec>''')
    return buf.getvalue()
class Tests(unittest.TestCase):
    def test_run_outcomes(self):
        stats={"notices":{"general":40,"academic":40},"notice_failures":0,"attachment_failures":5}
        self.assertEqual(run_outcome(stats),("partial",0))
        self.assertEqual(run_outcome(stats,1),("failed",1))
        self.assertEqual(run_outcome(stats,strict=True),("failed",1))
        self.assertEqual(run_outcome(dict(stats,notice_failures=1)),("failed",1))
        self.assertEqual(run_outcome(dict(stats,notices={})),("failed",1))
        self.assertEqual(run_outcome(dict(stats,attachment_failures=0)),("ok",0))
    def test_list(self):
        row=list(parse_list(LIST,"https://www.kau.ac.kr/kaulife/notice.php","general"))[0]
        self.assertEqual(row["notice_id"],"10001");self.assertEqual(row["department"],"테스트부서")
        self.assertNotIn("테스트부서",row["title"]);self.assertTrue(row["has_attachment"])
        self.assertEqual(row["source_url"],canonical("general","10001"))
    def test_detail(self):
        r=parse_detail(DETAIL,"https://www.kau.ac.kr/kaulife/acdnoti.php")
        self.assertEqual(r["attachments"][0]["source_url"],"https://www.kau.ac.kr/upfile/2099/01/01/example.hwp")
        self.assertIn("첨부파일 참고",r["content"]);self.assertNotIn("ignore",r["content"])
        self.assertEqual(r["tables"][0]["rows"],[["납부","12/23"]])
    def test_missing_board(self):
        with self.assertRaises(ValueError):list(parse_list("<html>blocked</html>","https://www.kau.ac.kr","academic"))
    def test_hwpx_table(self):
        x=extract(hwpx_fixture(),"안내.hwpx")
        self.assertIn("2027년 신청 안내",x["text"]);self.assertIn("신청 기간 | 1월 10일",x["text"])
        self.assertIn("신청서 제출",x["text"])
        self.assertEqual(x["units"][0]["tables"][0]["cells"][1]["col"],1)
        self.assertEqual(x["status"],"ok")
    def test_mislabeled_hwp_recovers_hwpx(self):
        result=extract(hwpx_fixture(),"안내.hwp",recover=True)
        self.assertEqual(result["format"],"hwpx")
        self.assertEqual(result["declared_format"],"hwp")
        self.assertEqual(result["status"],"ok")
        self.assertIn("신청 기간",result["text"])
        with self.assertRaises(ValueError): extract(b"<html>not a document</html>","안내.hwp",recover=True)
    def test_mislabeled_private_document_stays_blocked(self):
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,"w") as z:
            z.writestr("Contents/section0.xml","<sec><p><run><t>학번 성명</t></run></p></sec>")
        result=extract(buf.getvalue(),"안내.hwp",recover=True)
        self.assertEqual(result["status"],"privacy_review")
        self.assertEqual(result["units"],[])
    def test_pdf_recovery_ocr_is_bounded_and_review_only(self):
        from parsers import extract_pdf
        page=Mock(); page.extract_text.return_value=""; page.extract_tables.return_value=[]; page.images=[{}]
        doc=Mock(); doc.pages=[page]*5
        manager=Mock(); manager.__enter__=Mock(return_value=doc); manager.__exit__=Mock(return_value=False)
        with patch("parsers.pdfplumber.open",return_value=manager), patch("parsers.pdf_page_ocr",return_value="가상 신청 안내") as ocr:
            result=extract_pdf(b"synthetic",recover=True)
            self.assertEqual(ocr.call_count,3)
            self.assertIn("가상 신청 안내",result["units"][0]["text"])
            self.assertTrue(result["units"][0]["needs_ocr_review"])
            self.assertTrue(result["warnings"])
        with patch("parsers.pdfplumber.open",return_value=manager), patch("parsers.pdf_page_ocr",return_value="학번 성명"):
            result=extract_pdf(b"synthetic",recover=True)
            self.assertEqual(result["status"],"privacy_review")
            self.assertFalse(result["units"])
    def test_pdf_worker_timeout_kills_process_group(self):
        import subprocess, signal
        from parsers import pdf_page_ocr, ParseFailure
        proc=Mock(pid=12345)
        proc.communicate.side_effect=[subprocess.TimeoutExpired("worker",0.01),(b"",None)]
        with patch("parsers.subprocess.Popen",return_value=proc) as spawn, patch("parsers.os.killpg") as kill:
            with self.assertRaisesRegex(ParseFailure,"OCR_TIMEOUT"):
                pdf_page_ocr(b"synthetic",1,0.01)
            self.assertTrue(spawn.call_args.kwargs["start_new_session"])
            kill.assert_called_once_with(12345,signal.SIGKILL)
            self.assertEqual(proc.communicate.call_count,2)
    def test_pdf_worker_success_returns_ocr(self):
        from parsers import pdf_page_ocr
        proc=Mock(returncode=0)
        proc.communicate.return_value=("가상 신청 안내".encode(),None)
        with patch("parsers.subprocess.Popen",return_value=proc):
            self.assertEqual(pdf_page_ocr(b"synthetic",1,1),"가상 신청 안내")
            self.assertEqual(proc.communicate.call_args.kwargs["input"],b"synthetic")
            self.assertLessEqual(proc.communicate.call_args.kwargs["timeout"],1)
    def test_xlsx_sheet_and_privacy(self):
        from openpyxl import Workbook
        def make(rows):
            wb=Workbook()
            for row in rows: wb.active.append(row)
            buf=io.BytesIO(); wb.save(buf); wb.close()
            return buf.getvalue()
        good=extract(make([["기간","일정"],["신청","2099-01-01"]]),"example.xlsx")
        self.assertEqual(good["status"],"review_required")
        self.assertIn("신청",good["text"])
        private=extract(make([["학번","성명"],["999999","가상값"]]),"example.xlsx")
        self.assertEqual(private["status"],"privacy_review")
        self.assertFalse(private["text"])
        self.assertFalse(private["units"])
    def test_standalone_filename_privacy_preflight(self):
        fetch=Mock();store=Mock()
        result=attachment({"filename":"학번.xlsx","source_url":"https://www.kau.ac.kr/sheet.xlsx"},fetch,store)
        self.assertEqual(result["parse_status"],"privacy_review")
        fetch.get.assert_not_called()
        store.savefile.assert_not_called()
        self.assertEqual(extract(b"synthetic","학번.xlsx")["status"],"privacy_review")
    def test_backfill_preserves_recovered_and_failed_attachments_on_200(self):
        row=list(parse_list(LIST,"https://www.kau.ac.kr/kaulife/notice.php","general"))[0]
        detail=DETAIL.replace("example.hwp","example.xlsx").replace("안내.hwp","안내.xlsx")
        def stats(): return {"notices":{},"attachments":{},"changed":0,"notice_failures":0,"attachment_failures":0}
        with tempfile.TemporaryDirectory() as td:
            store=Store(Path(td)/"state.db");fetch=Mock()
            fetch.get.return_value=(200,{},detail)
            ingest(dict(row),fetch,store,stats(),backfill=True)
            for status in ("review_required","failed","privacy_review"):
                old=store.get(row["id"])
                old["attachments"][0].update(parse_status=status,attachment_revision="2")
                if status=="review_required": old["attachments"][0]["extracted"]={"text":"synthetic"}
                prior=dict(old["attachments"][0]); store.save(old)
                fetch.reset_mock(); ingest(dict(row),fetch,store,stats(),backfill=True)
                self.assertEqual(store.get(row["id"])["attachments"][0],prior)
                self.assertEqual(fetch.get.call_count,1)
            store.close()
    def test_xls_sheet(self):
        import xlwt
        wb=xlwt.Workbook(); sheet=wb.add_sheet("Schedule")
        sheet.write(0,0,"기간"); sheet.write(0,1,"신청")
        buf=io.BytesIO(); wb.save(buf)
        result=extract(buf.getvalue(),"example.xls")
        self.assertEqual(result["status"],"review_required")
        self.assertIn("신청",result["text"])
    def test_image_ocr_and_privacy(self):
        from PIL import Image
        import subprocess
        buf=io.BytesIO(); Image.new("RGB",(80,40),"white").save(buf,format="PNG")
        for output,status in [("가상 신청 안내","review_required"),("학번 성명","privacy_review")]:
            with patch("parsers.subprocess.run",return_value=subprocess.CompletedProcess([],0,output.encode(),b"")) as proc:
                result=extract(buf.getvalue(),"example.png")
                self.assertEqual(result["status"],status)
                self.assertIn("kor+eng",proc.call_args.args[0])
                if status=="privacy_review": self.assertFalse(result["text"])
    def test_zip_safe_and_privacy(self):
        def make(name):
            buf=io.BytesIO()
            with zipfile.ZipFile(buf,"w") as z:
                z.writestr(name,hwpx_fixture())
                z.writestr("../executable.exe",b"not executed")
            return buf.getvalue()
        good=extract(make("../fixture.hwpx"),"example.zip")
        self.assertIn("신청",good["text"])
        self.assertEqual(good["status"],"review_required")
        self.assertNotIn("fixture",str(good))
        private=extract(make("명단.hwpx"),"example.zip")
        self.assertEqual(private["status"],"privacy_review")
        self.assertEqual(private["units"],[])
    def test_error_code_and_size(self):
        from parsers import ParseFailure
        from crawler import attachment_error, CurlError
        with self.assertRaises(ParseFailure) as caught: extract(b"bad","example.pdf")
        self.assertEqual(attachment_error(caught.exception),"INVALID_PDF_SIGNATURE")
        self.assertEqual(attachment_error(HTTPError(404)),"HTTP_404")
        self.assertEqual(attachment_error(CurlError(28)),"CURL_28")
    def test_selective_retry_preserves_siblings_and_checkpoint(self):
        from crawler import retry_attachments
        url="https://www.kau.ac.kr/example.hwpx"
        good={"filename":"existing.pdf","source_url":"https://www.kau.ac.kr/existing.pdf","parse_status":"ok","extracted":{"text":"unchanged"}}
        row={"id":"general:1","category":"general","content":"synthetic","status":"review_required","attachments":[dict(good),{"filename":"example.hwpx","source_url":url,"parse_status":"failed"}]}
        store=Mock(); store.get.return_value=row; store.attachment_candidates.return_value=[("general:1",url)]
        store.file.return_value=None
        fetch=Mock(); fetch.get.return_value=(200,{},hwpx_fixture())
        stats={"attachment_failures":0}
        retry_attachments(store,fetch,stats,2,["general"])
        self.assertEqual(fetch.get.call_count,1)
        self.assertEqual(fetch.get.call_args.args[0],url)
        self.assertEqual(row["attachments"][0],good)
        self.assertEqual(row["attachments"][1]["parse_status"],"ok")
        self.assertEqual(stats["attachment_reprocessed"],{"ok":1})
        store.checkpoint_page.assert_not_called()
        store.record_detail.assert_not_called()
        store.record_attachment_attempt.assert_called_once_with("general:1",url,"ok")
    def test_mislabeled_xlsx_and_hwp_spreadsheet_recovery(self):
        from openpyxl import Workbook
        wb=Workbook(); wb.active.append(["신청 기간","가상 일정"])
        buf=io.BytesIO(); wb.save(buf); wb.close()
        for filename in ("안내.xls","안내.hwp"):
            result=extract(buf.getvalue(),filename,recover=True)
            self.assertEqual(result["format"],"xlsx")
            self.assertEqual(result["status"],"review_required")
            self.assertIn("신청 기간",result["text"])
        result=extract(hwpx_fixture(),"안내.xls",recover=True)
        self.assertEqual(result["format"],"hwpx")
        self.assertEqual(result["status"],"ok")
    def test_html_error_classified_without_content(self):
        from parsers import ParseFailure
        with self.assertRaisesRegex(ParseFailure,"HTML_RESPONSE"):
            extract(b"<!doctype html><html>unavailable</html>","안내.hwp",recover=True)
    def test_zip_larger_directory_keeps_bounded_review(self):
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,"w") as z:
            for i in range(15): z.writestr(f"file{i}.hwpx",hwpx_fixture())
        result=extract(buf.getvalue(),"안내.zip",recover=True)
        self.assertEqual(len(result["units"]),12)
        self.assertEqual(result["status"],"review_required")
        self.assertIn("archive member extraction budget reached",result["warnings"])
    def test_zip_privacy_after_member_budget(self):
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,"w") as z:
            for i in range(13): z.writestr(f"file{i}.hwpx",hwpx_fixture())
            z.writestr("명단.hwpx",hwpx_fixture())
        self.assertEqual(extract(buf.getvalue(),"안내.zip",recover=True)["status"],"privacy_review")
    def test_missing_attachment_uses_only_unique_public_replacement(self):
        from crawler import recover_attachment
        old="https://www.kau.ac.kr/upfile/old.hwp"; new="https://www.kau.ac.kr/upfile/new.hwp"
        notice="https://www.kau.ac.kr/kaulife/notice.php?mode=read"
        meta={"filename":"테스트 안내.hwp","source_url":old}
        row={"source_url":notice,"title":"가상 공지","attachments":[meta]}
        html=DETAIL.replace("../upfile/2099/01/01/example.hwp",new)
        fetch=Mock(); store=Mock(); store.file.return_value=None
        fetch.get.side_effect=[HTTPError(404),(200,{},html),(200,{},hwpx_fixture())]
        result=recover_attachment(meta,row,fetch,store)
        self.assertEqual(result["source_url"],new)
        self.assertEqual(result["parse_status"],"ok")
        self.assertEqual([c.args[0] for c in fetch.get.call_args_list],[old,notice,new])
        for bad in (html.replace(new,"https://example.com/new.hwp"),html.replace("</li>",f'<a href="{new}" download="테스트 안내.hwp">중복</a></li>')):
            fetch.reset_mock(); fetch.get.side_effect=[HTTPError(404),(200,{},bad)]
            with self.assertRaises(HTTPError): recover_attachment(meta,row,fetch,store)
            self.assertEqual(fetch.get.call_count,2)
    def test_404_recovery_preserves_successful_sibling(self):
        from crawler import retry_attachments
        old="https://www.kau.ac.kr/upfile/old.hwp"; new="https://www.kau.ac.kr/upfile/new.hwp"
        good={"filename":"good.pdf","source_url":"https://www.kau.ac.kr/good.pdf","parse_status":"ok"}
        row={"id":"general:1","source_url":canonical("general","1"),"title":"안내","content":"가상 공지","status":"review_required","attachments":[dict(good),{"filename":"테스트 안내.hwp","source_url":old,"parse_status":"failed"}]}
        store=Mock(); store.get.return_value=row; store.file.return_value=None
        store.attachment_candidates.return_value=[("general:1",old)]
        fetch=Mock(); fetch.get.side_effect=[HTTPError(404),(200,{},DETAIL.replace("../upfile/2099/01/01/example.hwp",new)),(200,{},hwpx_fixture())]
        retry_attachments(store,fetch,{"attachment_failures":0},2,["general"])
        self.assertEqual(row["attachments"][0],good)
        self.assertEqual(row["attachments"][1]["source_url"],new)
        store.checkpoint_page.assert_not_called()
        store.record_detail.assert_not_called()
    def test_recovery_detects_image_and_pdf_signatures(self):
        from parsers import PNG_MAGIC
        with patch("parsers.extract_image",return_value={"format":"png","units":[{"text":"가상 안내"}],"warnings":["OCR review"]}) as parser:
            result=extract(PNG_MAGIC+b"fixture","안내.hwp",recover=True)
            self.assertEqual(result["format"],"png")
            self.assertEqual(result["status"],"review_required")
            parser.assert_called_once()
        with patch("parsers.extract_pdf",return_value={"format":"pdf","units":[{"text":"가상 안내"}],"warnings":[]}) as parser:
            result=extract(b" \r\n%PDF-1.4","안내.hwp",recover=True)
            self.assertEqual(result["format"],"pdf")
            parser.assert_called_once()
    def test_recovery_html_legacy_or_unknown_are_never_indexed(self):
        from parsers import ParseFailure
        for data,code in ((b"<!--error--><script>bad</script>","HTML_RESPONSE"),
                          ("<html>error</html>".encode("utf-16"),"HTML_RESPONSE"),
                          (b"HWP Document File V3.00"+bytes(32),"LEGACY_HWP_UNSUPPORTED"),
                          (b"random %PDF-1.4","INVALID_OLE_SIGNATURE")):
            with self.subTest(code=code),self.assertRaisesRegex(ParseFailure,code):
                extract(data,"안내.hwp",recover=True)
    def test_mislabeled_archive_and_nested_archive_safety(self):
        def archive(name,data):
            buf=io.BytesIO()
            with zipfile.ZipFile(buf,"w") as z: z.writestr(name,data)
            return buf.getvalue()
        plain=archive("notice.hwpx",hwpx_fixture())
        result=extract(plain,"안내.hwp",recover=True)
        self.assertEqual(result["format"],"zip")
        self.assertEqual(result["status"],"review_required")
        self.assertIn("신청",result["text"])
        nested=extract(archive("nested.hwp",plain),"outer.zip",recover=True)
        self.assertEqual(nested["text"],"")
        self.assertEqual(nested["status"],"review_required")
    def test_docx_recovery_and_privacy(self):
        def docx(text,ambiguous=False):
            buf=io.BytesIO()
            with zipfile.ZipFile(buf,"w") as z:
                z.writestr("[Content_Types].xml","<Types/>")
                z.writestr("word/document.xml",f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>')
                if ambiguous: z.writestr("xl/workbook.xml","<workbook/>")
            return buf.getvalue()
        from parsers import ParseFailure
        for filename in ("안내.hwp","안내.docx"):
            result=extract(docx("가상 신청 안내"),filename,recover=True)
            self.assertEqual(result["format"],"docx")
            self.assertEqual(result["status"],"review_required")
            self.assertIn("가상 신청",result["text"])
        self.assertEqual(extract(docx("학번 성명"),"안내.hwp",recover=True)["status"],"privacy_review")
        with self.assertRaisesRegex(ParseFailure,"AMBIGUOUS_DOCUMENT_FORMAT"):
            extract(docx("가상",True),"안내.hwp",recover=True)
    def test_invalid_download_checks_unique_replacement(self):
        from crawler import recover_attachment
        from parsers import ParseFailure
        old="https://www.kau.ac.kr/upfile/old.hwp"; new="https://www.kau.ac.kr/upfile/new.hwp"
        meta={"filename":"테스트 안내.hwp","source_url":old}
        row={"source_url":canonical("general","1"),"title":"가상 공지","attachments":[meta]}
        store=Mock(); store.file.return_value=None
        html=DETAIL.replace("../upfile/2099/01/01/example.hwp",new)
        for bad_data in (b"not a document", b"<script>error</script>"):
            fetch=Mock(); fetch.get.side_effect=[(200,{},bad_data),(200,{},html),(200,{},hwpx_fixture())]
            result=recover_attachment(meta,row,fetch,store)
            self.assertEqual(result["source_url"],new)
            self.assertEqual(result["parse_status"],"ok")
            self.assertEqual(fetch.get.call_count,3)
        fetch=Mock(); fetch.get.side_effect=[(200,{},b"not a document"),(200,{},html.replace(new,old))]
        with self.assertRaisesRegex(ParseFailure,"INVALID_OLE_SIGNATURE"):
            recover_attachment(meta,row,fetch,store)
        self.assertEqual(fetch.get.call_count,2)
    def test_retry_failure_does_not_erase_prior_review_text(self):
        from crawler import retry_attachments
        from parsers import ParseFailure,ATTACHMENT_REVISION
        url="https://www.kau.ac.kr/example.pdf"
        earlier={"filename":"example.pdf","source_url":url,"parse_status":"review_required","extracted":{"text":"가상 기존 텍스트"}}
        row={"id":"general:1","content":"가상","status":"review_required","attachments":[earlier.copy()]}
        store=Mock(); store.get.return_value=row; store.attachment_candidates.return_value=[(row["id"],url)]
        stats={"attachment_failures":0}
        with patch("crawler.recover_attachment",side_effect=ParseFailure("HTML_RESPONSE")):
            retry_attachments(store,Mock(),stats,2,["general"])
        result=row["attachments"][0]
        self.assertEqual(result["extracted"],earlier["extracted"])
        self.assertEqual(result["parse_status"],"review_required")
        self.assertEqual(result["attachment_revision"],ATTACHMENT_REVISION)
        self.assertEqual(stats["attachment_reprocessed"],{"failed":1})
        store.record_attachment_attempt.assert_called_once_with(row["id"],url,"failed")
        store.checkpoint_page.assert_not_called()
    def test_review_with_recovery_error_is_retried_and_cleared_on_success(self):
        from crawler import retry_attachments
        from parsers import ATTACHMENT_REVISION
        url="https://www.kau.ac.kr/notice.hwpx"
        old={"filename":"notice.hwpx","source_url":url,"parse_status":"review_required",
             "attachment_revision":ATTACHMENT_REVISION,"recovery_error":"HTML_RESPONSE",
             "extracted":{"text":"가상 기존 텍스트"}}
        row={"id":"general:1","content":"가상","status":"review_required","attachments":[old]}
        store=Mock(); store.get.return_value=row; store.attachment_candidates.return_value=[(row["id"],url)]
        store.file.return_value=None
        fetch=Mock(); fetch.get.return_value=(200,{},hwpx_fixture())
        stats={"attachment_failures":0}
        retry_attachments(store,fetch,stats,2,["general"])
        self.assertEqual(row["attachments"][0]["parse_status"],"ok")
        self.assertNotIn("recovery_error",row["attachments"][0])
        self.assertEqual(stats["attachment_reprocessed"],{"ok":1})
        store.checkpoint_page.assert_not_called()
    def test_replacement_same_bytes_empty_recovery_preserves_previous(self):
        from crawler import retry_attachments,digest
        from parsers import ATTACHMENT_REVISION
        old="https://www.kau.ac.kr/upfile/old.hwp"; new="https://www.kau.ac.kr/upfile/new.hwp"
        data=b"%PDF-1.4"
        previous={"filename":"테스트 안내.hwp","source_url":old,"sha256":digest(data),
                  "parse_status":"review_required","extracted":{"text":"가상 기존 텍스트"}}
        row={"id":"general:1","source_url":canonical("general","1"),"title":"가상 안내","content":"가상","status":"review_required","attachments":[previous]}
        store=Mock(); store.get.return_value=row; store.file.return_value=None
        store.attachment_candidates.return_value=[(row["id"],old)]
        fetch=Mock(); fetch.get.side_effect=[HTTPError(404),(200,{},DETAIL.replace("../upfile/2099/01/01/example.hwp",new)),(200,{},data)]
        stats={"attachment_failures":0}
        with patch("crawler.extract",return_value={"status":"review_required","text":""}):
            retry_attachments(store,fetch,stats,2,["general"])
        self.assertEqual(row["attachments"][0]["source_url"],old)
        self.assertEqual(row["attachments"][0]["extracted"],previous["extracted"])
        self.assertEqual(row["attachments"][0]["recovery_error"],"RECOVERY_EMPTY_EXTRACTION")
        self.assertEqual(row["attachments"][0]["attachment_revision"],ATTACHMENT_REVISION)
        self.assertEqual(stats["attachment_reprocessed"],{"failed":1})
        store.savefile.assert_not_called()
        store.checkpoint_page.assert_not_called()
    def test_same_bytes_empty_recovery_does_not_overwrite_cache(self):
        from crawler import digest
        from parsers import ParseFailure
        data=b"%PDF-1.4"; url="https://www.kau.ac.kr/example.pdf"
        meta={"filename":"example.pdf","source_url":url}
        previous={**meta,"sha256":digest(data),"parse_status":"review_required","extracted":{"text":"가상 기존 텍스트"}}
        store=Mock(); store.file.return_value=None
        fetch=Mock(); fetch.get.return_value=(200,{},data)
        with patch("crawler.extract",return_value={"status":"review_required","text":""}):
            with self.assertRaisesRegex(ParseFailure,"RECOVERY_EMPTY_EXTRACTION"):
                attachment(meta,fetch,store,force=True,previous=previous)
        store.savefile.assert_not_called()
    def test_invalid_documents(self):
        for name in ("bad.pdf","bad.hwp","bad.hwpx"):
            with self.subTest(name=name),self.assertRaises(ValueError):extract(b"<html>error</html>",name)
    def test_mask(self):
        self.assertNotIn("010-0000-0000",safe_text("연락 010-0000-0000"))
        self.assertIn("02-000-0000",safe_text("02-000-0000"))
    def test_hwp_table_cells(self):
        header=bytearray(28);struct.pack_into("<HH",header,4,1,2)
        def cell(col,text):
            b=bytearray(47);struct.pack_into("<HHHH",b,8,col,0,1,1)
            return [(72,2,bytes(b)),(67,3,text.encode("utf-16le"))]
        tables,warnings=hwp_tables([(77,2,bytes(header)),*cell(0,"기간"),*cell(1,"1월 10일")])
        self.assertEqual(tables[0]["rows"],[["기간","1월 10일"]]);self.assertEqual(warnings,[])
        tables,warnings=hwp_tables([(77,2,bytes(header)),*cell(0,"기간")])
        self.assertFalse(tables);self.assertTrue(warnings)
    def test_hwp_text(self):
        self.assertEqual(paragraph_text("학점교류".encode("utf-16le")),"학점교류")
    def test_store_update_and_atomic_export(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td);s=Store(p/"state.db");r={"id":"general:1","content":"a"}
            self.assertTrue(s.save(r));self.assertFalse(s.save(r))
            r["content"]="b";self.assertTrue(s.save(r))
            s.export(p/"records.jsonl");self.assertEqual(json.loads((p/"records.jsonl").read_text())["content"],"b");s.close()
    def test_file_cache(self):
        with tempfile.TemporaryDirectory() as td:
            s=Store(Path(td)/"state.db");f=Mock()
            f.get.return_value=(200,{"etag":"x"},hwpx_fixture())
            a={"filename":"안내.hwpx","source_url":"https://www.kau.ac.kr/upfile/a.hwpx"}
            r=attachment(a,f,s);self.assertEqual(r["parse_status"],"ok")
            f.get.return_value=(304,{},b"")
            self.assertEqual(attachment(a,f,s)["sha256"],r["sha256"]);self.assertEqual(f.get.call_args.args[2],{"If-None-Match":"x"});s.close()
    def test_attachment_reparse_changed_hash(self):
        with tempfile.TemporaryDirectory() as td:
            s=Store(Path(td)/"state.db");f=Mock()
            a={"filename":"안내.hwpx","source_url":"https://www.kau.ac.kr/upfile/a.hwpx"}
            f.get.return_value=(200,{},hwpx_fixture());first=attachment(a,f,s)
            # Different archive bytes, same actual content: parser reprocesses and updates SHA.
            buf=io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(hwpx_fixture())) as src,zipfile.ZipFile(buf,"w") as dst:
                for n in src.namelist():dst.writestr(n,src.read(n))
                dst.writestr("version.txt","changed")
            f.get.return_value=(200,{},buf.getvalue());second=attachment(a,f,s)
            self.assertNotEqual(first["sha256"],second["sha256"]);s.close()
    def test_incremental_metadata_and_conditional_detail(self):
        row=list(parse_list(LIST,"https://www.kau.ac.kr/kaulife/notice.php","general"))[0]
        detail=DETAIL.replace("안내.hwp","안내.txt")
        with tempfile.TemporaryDirectory() as td:
            store=Store(Path(td)/"state.db")
            store.detail_check=Mock(return_value=None)
            store.needs_retry=Mock(return_value=False)
            store.record_detail=Mock()
            fetch=Mock(return_value=None); fetch.get.return_value=(200,{"etag":"v1"},detail)
            def stats():return {"notices":{},"attachments":{},"changed":0,"notice_failures":0,"attachment_failures":0}
            a=stats();ingest(dict(row),fetch,store,a)
            self.assertEqual(a["new"],1)
            store.detail_check.return_value=(list_hash(row),"v1",None,__import__("parsers").PARSER_VERSION,1)
            b=stats();fetch.get.return_value=(304,{},b"")
            ingest(dict(row),fetch,store,b)
            self.assertEqual(b["unchanged"],1)
            self.assertEqual(fetch.get.call_args.kwargs["headers"],{"If-None-Match":"v1"})
            fetch.reset_mock();c=stats();ingest(dict(row),fetch,store,c,recheck_minutes=30)
            self.assertEqual(c["skipped_known"],1);fetch.get.assert_not_called()
            row2=dict(row,title="수정 공지")
            fetch.get.return_value=(200,{"etag":"v2"},detail.replace("신청 안내","변경 내용"))
            d=stats();ingest(row2,fetch,store,d,recheck_minutes=30)
            self.assertEqual(d["updated"],1)
            self.assertEqual(fetch.get.call_args.kwargs["headers"],{})
            store.close()
    def test_backfill_checkpoint_not_advanced_on_block(self):
        args=Mock(board=["general"],batch_pages=1,retry_limit=5)
        store=Mock();store.backfill_state.return_value=(1,1,False,False);store.pending_notices.return_value=[]
        fetch=Mock();fetch.get.return_value=(200,{},LIST)
        with patch("crawler.ingest",side_effect=HTTPError(429)):
            with self.assertRaises(HTTPError):run_backfill(args,fetch,store,{})
        store.checkpoint_page.assert_not_called()
        with patch("crawler.ingest"):
            run_backfill(args,fetch,store,{})
        store.checkpoint_page.assert_called_once()
    def test_backfill_repeat_page_guard(self):
        args=Mock(board=["general"],batch_pages=1,retry_limit=5)
        store=Mock();store.backfill_state.return_value=(2,1,False,False);store.pending_notices.return_value=[]
        nonterminal=LIST.replace("<td>1</td>","<td>21</td>",1)
        fetch=Mock();fetch.get.return_value=(200,{},nonterminal)
        from crawler import digest,encode
        rows=list(parse_list(nonterminal,"https://www.kau.ac.kr/kaulife/notice.php","general"))
        store.page_signature.return_value=digest(encode([list_hash(r) for r in rows]).encode())
        with self.assertRaises(RuntimeError):run_backfill(args,fetch,store,{})
        store.checkpoint_page.assert_not_called()
        store.finish_backfill_pass.assert_not_called()
    def test_backfill_stale_previous_signature_continues(self):
        from crawler import digest,encode,board_url
        args=Mock(board=["general"],batch_pages=1,retry_limit=5)
        store=Mock();store.backfill_state.return_value=(127,1,False,False);store.pending_notices.return_value=[]
        current=LIST.replace("<td>1</td>","<td>1500</td>",1)
        previous=current.replace("seq=10001","seq=10002")
        signature=digest(encode([list_hash(r) for r in parse_list(current,board_url("general",127),"general")]).encode())
        store.page_signature.return_value=signature
        fetch=Mock();fetch.get.side_effect=[(200,{},current),(200,{},previous)]
        with patch("crawler.ingest") as ingest_mock:
            run_backfill(args,fetch,store,{})
        ingest_mock.assert_called_once()
        store.checkpoint_page.assert_called_once_with("general",127,signature)
        store.finish_backfill_pass.assert_not_called()
    def test_backfill_terminal_repeat_finishes_only_that_board(self):
        from crawler import digest,encode,board_url
        args=Mock(board=["academic","general"],batch_pages=1,retry_limit=5)
        store=Mock();store.backfill_state.return_value=(127,1,False,False);store.pending_notices.return_value=[]
        final_sig=digest(encode([list_hash(r) for r in parse_list(LIST,board_url("academic",127),"academic")]).encode())
        store.page_signature.side_effect=lambda category,page: final_sig if category=="academic" else "different"
        general=LIST.replace("<td>1</td>","<td>1500</td>",1)
        fetch=Mock();fetch.get.side_effect=[(200,{},LIST),(200,{},LIST),(200,{},general)]
        with patch("crawler.ingest") as ingest_mock:
            run_backfill(args,fetch,store,{})
        store.finish_backfill_pass.assert_called_once_with("academic",127,force_verify=False)
        self.assertEqual(store.checkpoint_page.call_args.args[:2],("general",127))
        ingest_mock.assert_called_once()
    def test_backfill_stale_terminal_refreshes_and_forces_verification(self):
        args=Mock(board=["academic"],batch_pages=1,retry_limit=5)
        store=Mock();store.backfill_state.return_value=(127,2,False,False);store.pending_notices.return_value=[]
        store.page_signature.return_value="stale"
        fetch=Mock();fetch.get.return_value=(200,{},LIST)
        with patch("crawler.ingest") as ingest_mock:
            run_backfill(args,fetch,store,{})
        ingest_mock.assert_called_once()
        store.finish_backfill_pass.assert_called_once_with("academic",127,force_verify=True)
        store.checkpoint_page.assert_not_called()
    def test_backfill_terminal_candidate_not_repeated_is_collected(self):
        args=Mock(board=["academic"],batch_pages=1,retry_limit=5)
        store=Mock();store.backfill_state.return_value=(126,1,False,False);store.pending_notices.return_value=[]
        store.page_signature.return_value="previous"
        previous=LIST.replace("<td>1</td>","<td>21</td>",1).replace("seq=10001","seq=10002")
        fetch=Mock();fetch.get.side_effect=[(200,{},LIST),(200,{},previous)]
        with patch("crawler.ingest") as ingest_mock:
            run_backfill(args,fetch,store,{})
        ingest_mock.assert_called_once()
        store.checkpoint_page.assert_called_once()
        store.finish_backfill_pass.assert_not_called()
    def test_429_not_retried(self):
        f=Fetcher();f._one=Mock(return_value=(429,{},b""))
        with self.assertRaises(HTTPError):f.get("https://www.kau.ac.kr/",check_robots=False)
        self.assertEqual(f._one.call_count,1)
    def test_allowed_hosts(self):
        for url in ["http://www.kau.ac.kr", "https://kau.ac.kr.evil.com","https://user@kau.ac.kr","https://kau.ac.kr:444/"]:
            with self.subTest(url=url),self.assertRaises(ValueError):valid_url(url)
    def test_redirect_validation(self):
        f=Fetcher();f._one=Mock(return_value=(302,{"location":"https://outside.example/"} ,b""))
        with self.assertRaises(ValueError):f.get("https://www.kau.ac.kr/",check_robots=False)
    def test_robots_denied(self):
        f=Fetcher();f._one=Mock(return_value=(200,{},b"User-agent: *\nDisallow: /kaulife/"))
        with self.assertRaises(PermissionError):f.get("https://www.kau.ac.kr/kaulife/notice.php")
if __name__=="__main__":unittest.main()

