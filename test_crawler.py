import io,json,tempfile,unittest,zipfile
from pathlib import Path
from unittest.mock import Mock
from crawler import parse_list,parse_detail,Store,attachment,valid_url,canonical,Fetcher,HTTPError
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
