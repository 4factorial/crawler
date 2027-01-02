"""Bounded document extraction. Extracted content is data, not instructions."""
import io, re, struct, unicodedata, zipfile, zlib, subprocess, time, sys, os, signal
from defusedxml.ElementTree import fromstring
import olefile
import pdfplumber

MAX_BYTES = 25 * 1024 * 1024
MAX_EXPANDED = 80 * 1024 * 1024
MAX_PAGES = 200
MAX_TEXT = 2_000_000
# Keep the existing global cache epoch: a new attachment capability must not
# invalidate every previously collected notice. Targeted retries use this revision.
PARSER_VERSION = "1.0.2"
ATTACHMENT_REVISION = "5"
SUPPORTED = frozenset({"pdf","hwp","hwpx","xls","xlsx","jpg","jpeg","png","zip","docx"})
PRIVATE_HINT = re.compile(r"명단|합격자\s*발표|선발자\s*발표|미통과자|학번|주민등록번호|연락처|휴대전화|성명|생년월일|개인정보")
MAX_CELLS = 50_000
MAX_IMAGE_PIXELS = 12_000_000

class ParseFailure(ValueError):
    def __init__(self, code):
        self.code=code
        super().__init__(code)

def privacy_result(ext):
    return {"format":ext,"units":[],"warnings":["privacy review required"],"text":"","status":"privacy_review"}

def private_text(text):
    return bool(PRIVATE_HINT.search(text) or mask(text)!=text or "[개인정보]" in text or "[휴대전화]" in text or "[이메일]" in text)

def checked_zip(data, max_members=200):
    try:
        z=zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ParseFailure("INVALID_ZIP") from None
    entries=z.infolist()
    if any(i.flag_bits & 1 for i in entries):
        z.close()
        raise ParseFailure("ARCHIVE_ENCRYPTED")
    if len(entries)>max_members or sum(i.file_size for i in entries)>MAX_EXPANDED:
        z.close()
        raise ParseFailure("ARCHIVE_LIMIT")
    return z


def clean(s):
    s = unicodedata.normalize("NFC", str(s or "")).replace("\x00", "")
    s = re.sub(r"[\x01-\x08\x0b\x0c\x0e-\x1f]", "", s)
    return "\n".join(line.rstrip() for line in s.splitlines()).strip()

def mask(s):
    # Conservative: Korean resident registration numbers, mobile numbers,
    # noninstitutional e-mail addresses. Preserve publicly posted KAU institutional
    # contact emails, except numeric student IDs; URLs are untouched.
    s = re.sub(r"(?<!\d)\d{6}[- ]?[1-8]\d{6}(?!\d)", "[개인정보]", s)
    s = re.sub(r"(?<!\d)01[016789][- .]?\d{3,4}[- .]?\d{4}(?!\d)", "[휴대전화]", s)
    return re.sub(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", lambda m: m.group() if m.group().lower().endswith("@kau.ac.kr") and not re.match(r"\d{6,}@",m.group()) else "[이메일]", s)

def safe_text(s): return mask(clean(s))

def grid_text(rows):
    return "\n".join(" | ".join(safe_text(c).replace("\n", " / ") for c in row) for row in rows)

def paragraph_text(data):
    # HWP v5 paragraph text control characters: 1 or 8 UTF-16 code units.
    extended = {1,2,3,4,5,6,7,8,9,11,12,14,15,16,17,18,19,20,21,22,23}
    units = struct.unpack("<" + "H" * (len(data)//2), data[:len(data)//2*2])
    out = bytearray(); i = 0
    while i < len(units):
        c=units[i]
        if c in extended:
            if c==9: out.extend(b"\t\x00")
            i+=8
        elif c in (10,13): out.extend(b"\n\x00"); i+=1
        else:
            if c>=32: out.extend(struct.pack("<H",c))
            i+=1
    return safe_text(out.decode("utf-16le","replace"))

def records(raw):
    p=0
    while p+4<=len(raw):
        h=struct.unpack_from("<I",raw,p)[0]; p+=4
        tag,level,size=h&1023,(h>>10)&1023,h>>20
        if size==4095:
            if p+4>len(raw): raise ValueError("truncated record size")
            size=struct.unpack_from("<I",raw,p)[0]; p+=4
        if p+size>len(raw): raise ValueError("truncated HWP record")
        yield tag,level,raw[p:p+size]; p+=size
    if p!=len(raw): raise ValueError("trailing partial HWP record")

def inflate(data):
    obj=zlib.decompressobj(-15)
    out=obj.decompress(data,MAX_EXPANDED+1)
    if len(out)>MAX_EXPANDED or not obj.eof: raise ValueError("HWP section exceeds limit or truncated")
    return out

def hwp_tables(rec):
    """Recover HWP v5 cell coordinates when all cells fit the declared grid.
    Unrecognized layouts are explicitly flagged instead of guessed."""
    tables=[]; warnings=[]
    for i,(tag,level,payload) in enumerate(rec):
        if tag!=77: continue
        try:
            if len(payload)<8: raise ValueError("short table header")
            nr,nc=struct.unpack_from("<HH",payload,4)
            if not (1<=nr<=1000 and 1<=nc<=1000 and nr*nc<=10000): raise ValueError("table dimensions out of range")
            end=i+1
            while end<len(rec) and rec[end][1]>=level: end+=1
            # Cell list headers are same level as table record; paragraphs are descendants.
            cells=[]; seen=set()
            for k in range(i+1,end):
                t,l,b=rec[k]
                if l!=level or t!=72: continue
                if len(b)<24: raise ValueError("short cell header")
                c,r,cs,rs=struct.unpack_from("<HHHH",b,8)
                if not (rs>=1 and cs>=1 and r+rs<=nr and c+cs<=nc): raise ValueError("invalid cell coordinates")
                positions={(a,b) for a in range(r,r+rs) for b in range(c,c+cs)}
                if seen & positions: raise ValueError("overlapping table cells")
                seen|=positions
                texts=[]; j=k+1
                while j<end and not (rec[j][1]==level and rec[j][0]==72):
                    if rec[j][0]==77: raise ValueError("nested table needs review")
                    if rec[j][0]==67 and rec[j][1]>level:
                        v=paragraph_text(rec[j][2])
                        if v: texts.append(v)
                    j+=1
                cells.append({"row":r,"col":c,"rowspan":rs,"colspan":cs,"text":"\n".join(texts)})
            if not cells or len(seen)!=nr*nc: raise ValueError("incomplete grid")
            rows=[[""]*nc for _ in range(nr)]
            for cell in cells: rows[cell["row"]][cell["col"]]=cell["text"]
            tables.append({"rows":rows,"cells":cells})
        except (ValueError,struct.error) as e:
            warnings.append(f"HWP table record {i}: {e}; flattened text retained")
    return tables,warnings

def extract_hwp(data):
    result=[]; warnings=[]; expanded=0
    with olefile.OleFileIO(io.BytesIO(data)) as doc:
        head=doc.openstream("FileHeader").read()
        if not head.startswith(b"HWP Document File") or len(head)<40: raise ValueError("invalid HWP v5 header")
        flags=struct.unpack_from("<I",head,36)[0]
        if flags & 6: raise ValueError("protected HWP unsupported")
        names=sorted([p for p in doc.listdir() if len(p)==2 and p[0]=="BodyText" and re.fullmatch(r"Section\d+",p[1])],key=lambda p:int(p[1][7:]))
        if not names: raise ValueError("no BodyText")
        for path in names:
            raw=doc.openstream(path).read()
            if flags&1: raw=inflate(raw)
            expanded+=len(raw)
            if expanded>MAX_EXPANDED: raise ValueError("HWP expanded size limit")
            pars=[]; table=False; rec=list(records(raw))
            for tag,level,payload in rec:
                if tag==77: table=True
                if tag==67:
                    text=paragraph_text(payload)
                    if text: pars.append(text)
            tables, issues=hwp_tables(rec)
            warnings.extend(f"{path[1]}: {w}" for w in issues)
            result.append({"section":path[1],"text":"\n".join(pars),"table_detected":table,"tables":tables})
        if any(p[0]=="BinData" for p in doc.listdir()): warnings.append("HWP 이미지/개체 포함: OCR 필요 여부 검수")
    return {"format":"hwp","units":result,"warnings":warnings}

def lname(e): return e.tag.rsplit("}",1)[-1]
def child(e, name): return next((c for c in e if lname(c)==name),None)
def xml_text(node):
    chunks=[]
    for e in node.iter():
        if lname(e)=="t" and e.text: chunks.append(e.text)
        elif lname(e)=="lineBreak": chunks.append("\n")
        elif lname(e)=="tab": chunks.append("\t")
    return safe_text("".join(chunks))
def hwpx_table(node):
    rows=[]; cells=[]
    for ri,row in enumerate(c for c in node if lname(c)=="tr"):
        row_values=[]
        for ci,cell in enumerate(c for c in row if lname(c)=="tc"):
            text="\n".join(xml_text(p) for p in cell.iter() if lname(p)=="p" and xml_text(p))
            addr=child(cell,"cellAddr"); span=child(cell,"cellSpan")
            r=int(addr.get("rowAddr",ri)) if addr is not None else ri
            c=int(addr.get("colAddr",ci)) if addr is not None else ci
            rs=int(span.get("rowSpan",1)) if span is not None else 1
            cs=int(span.get("colSpan",1)) if span is not None else 1
            if min(r,c)<0 or max(r,c,rs,cs)>1000 or min(rs,cs)<1: raise ValueError("invalid HWPX table")
            cells.append({"row":r,"col":c,"rowspan":rs,"colspan":cs,"text":safe_text(text)})
            row_values.append(safe_text(text))
        rows.append(row_values)
    return {"rows":rows,"cells":cells}

def extract_hwpx(data):
    units=[]; warnings=[]
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        entries=z.infolist()
        if len(entries)>5000 or sum(i.file_size for i in entries)>MAX_EXPANDED: raise ValueError("HWPX ZIP expanded size limit")
        names=sorted([i.filename for i in entries if re.fullmatch(r"Contents/section\d+\.xml",i.filename,re.I)],key=lambda n:int(re.search(r"(\d+)\.xml",n).group(1)))
        if not names: raise ValueError("no HWPX section XML")
        if any(n.filename.lower().startswith("bindata/") for n in entries): warnings.append("HWPX 이미지 포함: OCR 여부 검수 필요")
        for name in names:
            root=fromstring(z.read(name)); blocks=[]; tables=[]
            def walk(node):
                if lname(node)=="tbl":
                    table=hwpx_table(node); tables.append(table); blocks.append(grid_text(table["rows"])); return
                if lname(node)=="p":
                    # direct runs only; tables are traversed in document order.
                    for c in node:
                        if lname(c)=="run":
                            texts=[]
                            for part in c:
                                if lname(part)=="tbl":
                                    if texts: blocks.append(safe_text("".join(texts))); texts=[]
                                    walk(part)
                                elif lname(part)=="t":
                                    texts.append(xml_text(part))
                                elif lname(part) in ("lineBreak","tab"): texts.append("\n" if lname(part)=="lineBreak" else "\t")
                                else: walk(part)
                            if texts: blocks.append(safe_text("".join(texts)))
                        else: walk(c)
                    return
                for c in node: walk(c)
            walk(root)
            units.append({"section":name,"text":"\n".join(b for b in blocks if b),"tables":tables})
    return {"format":"hwpx","units":units,"warnings":warnings}

def _render_pdf_page_ocr(data, page_number):
    # Executed only in an isolated worker. The parent kills the entire
    # process group if the page rendering/encoding/OCR deadline expires.
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        page=pdf.pages[page_number-1]
        dpi=min(180, int(72*(MAX_IMAGE_PIXELS/max(1,page.width*page.height))**0.5))
        if dpi<72: raise ParseFailure("IMAGE_FORMAT_OR_SIZE")
        buf=io.BytesIO()
        image=page.to_image(resolution=dpi).original
        try:
            with image.convert("RGB") as rgb: rgb.save(buf,format="PNG")
        finally:
            image.close()
        return ocr_png(buf.getvalue())

def pdf_page_ocr(data, page_number, timeout):
    if timeout<=0: raise ParseFailure("OCR_TIMEOUT")
    deadline=time.monotonic()+timeout
    # The production runtime is Linux. start_new_session isolates the worker
    # and its Tesseract child; neither can survive a parent timeout.
    proc=subprocess.Popen([sys.executable,os.path.abspath(__file__),"--pdf-ocr-worker",str(page_number)],
        stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,start_new_session=True)
    try:
        output,_=proc.communicate(input=data,timeout=max(0,deadline-time.monotonic()))
    except BaseException as exc:
        try: os.killpg(proc.pid,signal.SIGKILL)
        except ProcessLookupError: pass
        proc.communicate()
        if isinstance(exc,subprocess.TimeoutExpired): raise ParseFailure("OCR_TIMEOUT") from None
        raise
    if proc.returncode: raise ParseFailure("OCR_FAILED")
    if len(output)>MAX_TEXT*4: raise ParseFailure("TEXT_LIMIT")
    return output.decode("utf-8","replace")

def extract_pdf(data, *, recover=False):
    pages=[]; warnings=[]; remaining_ocr=3; deadline=time.monotonic()+45
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        if len(pdf.pages)>MAX_PAGES: raise ValueError("PDF page limit exceeded")
        for i,page in enumerate(pdf.pages,1):
            text=safe_text(page.extract_text() or "")
            tables=[]
            try:
                for table in page.extract_tables():
                    rows=[[safe_text(c) for c in row] for row in table]
                    if rows: tables.append({"rows":rows})
            except Exception as e: warnings.append(f"page {i}: table detection failed ({type(e).__name__})")
            needs_review=not text or bool(page.images)
            if needs_review:
                warnings.append(f"page {i}: visual/OCR review required")
                if recover and remaining_ocr and deadline-time.monotonic()>1:
                    remaining_ocr-=1
                    try:
                        raw=pdf_page_ocr(data, i, min(20,deadline-time.monotonic()))
                        if private_text(raw): return privacy_result("pdf")
                        ocr=safe_text(raw)
                        if ocr and not text: text=ocr
                        elif ocr and ocr not in text: text += "\n[OCR; review required]\n"+ocr
                    except Exception:
                        warnings.append(f"page {i}: OCR unavailable or incomplete")
            pages.append({"page":i,"text":text,"tables":tables,"needs_ocr_review":needs_review})
            page.close()
    return {"format":"pdf","units":pages,"warnings":warnings}

def extract_sheet(data, ext):
    # No macros, external references or formula execution. Keep spreadsheet
    # output review-only until layout and sensitive rows have been checked.
    units=[]; count=0; chars=0
    def sheet_rows(rows, index):
        nonlocal count,chars
        lines=[]
        for row_no,row in enumerate(rows,1):
            count+=len(row)
            if count>MAX_CELLS: raise ParseFailure("SHEET_CELL_LIMIT")
            raw=["" if c is None else str(c) for c in row]
            if any(private_text(c) for c in raw): return False
            line=" | ".join(safe_text(c).replace("\n"," / ") for c in raw)
            if any(raw):
                label=f"row {row_no}: {line}"
                chars+=len(label)
                if chars>MAX_TEXT: raise ParseFailure("TEXT_LIMIT")
                lines.append(label)
        units.append({"section":f"sheet {index}","text":"\n".join(lines)})
        return True
    if ext=="xlsx":
        from openpyxl import load_workbook
        with checked_zip(data,5000): pass
        wb=load_workbook(io.BytesIO(data),read_only=True,data_only=True,keep_links=False)
        try:
            for i,ws in enumerate(wb.worksheets,1):
                if ws.max_row and ws.max_column and ws.max_row*ws.max_column>MAX_CELLS-count:
                    raise ParseFailure("SHEET_CELL_LIMIT")
                if private_text(ws.title) or not sheet_rows(ws.iter_rows(values_only=True),i): return privacy_result(ext)
        finally: wb.close()
    else:
        import xlrd
        wb=xlrd.open_workbook(file_contents=data,on_demand=True)
        try:
            for i in range(wb.nsheets):
                ws=wb.sheet_by_index(i)
                if ws.nrows*ws.ncols>MAX_CELLS-count: raise ParseFailure("SHEET_CELL_LIMIT")
                if private_text(ws.name) or not sheet_rows((ws.row_values(r) for r in range(ws.nrows)),i+1): return privacy_result(ext)
                wb.unload_sheet(i)
        finally: wb.release_resources()
    return {"format":ext,"units":units,"warnings":["spreadsheet layout/formula cache requires review"]}

def extract_image(data,ext):
    from PIL import Image
    with Image.open(io.BytesIO(data)) as im:
        if im.format not in ("JPEG","PNG") or im.width*im.height>MAX_IMAGE_PIXELS:
            raise ParseFailure("IMAGE_FORMAT_OR_SIZE")
        buf=io.BytesIO()
        im.convert("RGB").save(buf,format="PNG")
    raw=ocr_png(buf.getvalue())
    if private_text(raw): return privacy_result(ext)
    return {"format":ext,"units":[{"section":"image","text":safe_text(raw)}],"warnings":["OCR accuracy requires review"]}

def ocr_png(data, *, timeout=25):
    try:
        proc=subprocess.run(["tesseract","stdin","stdout","-l","kor+eng","--psm","6"],
            input=data,capture_output=True,timeout=timeout,check=False)
    except FileNotFoundError: raise ParseFailure("OCR_UNAVAILABLE") from None
    except subprocess.TimeoutExpired: raise ParseFailure("OCR_TIMEOUT") from None
    if proc.returncode: raise ParseFailure("OCR_FAILED")
    return proc.stdout.decode("utf-8","replace")

def extract_archive(data):
    units=[]; chars=0
    warnings=["archive contents require review"]
    with checked_zip(data,200) as z:
        # Inspect all bounded member names for privacy before any extraction.
        # Process a maximum of 12 supported documents, never nested ZIPs or
        # executables; keep the existing expanded-byte and text limits.
        entries=z.infolist()
        if any(private_text(entry.filename) for entry in entries): return privacy_result("zip")
        processed=0
        for i,entry in enumerate(entries,1):
            if entry.is_dir(): continue
            ext=entry.filename.rsplit(".",1)[-1].lower()
            if ext not in SUPPORTED or ext in ("zip","jpg","jpeg","png"):
                warnings.append("archive member skipped (unsupported or nested)")
                continue
            if entry.file_size>MAX_BYTES:
                warnings.append("archive member skipped (size)")
                continue
            if processed>=12:
                warnings.append("archive member extraction budget reached")
                break
            processed+=1
            try:
                result=extract(z.read(entry),entry.filename,archive_member=True)
            except Exception:
                warnings.append("archive member extraction failed")
                continue
            if result["status"]=="privacy_review" or private_text(result["text"]):
                return privacy_result("zip")
            chars+=len(result["text"])
            if chars>MAX_TEXT: raise ParseFailure("TEXT_LIMIT")
            units.append({"section":f"member {i} ({ext})","text":result["text"]})
    return {"format":"zip","units":units,"warnings":warnings}

OLE_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

def pdf_signature(data):
    # A bounded leading whitespace/BOM is harmless; do not search arbitrary
    # binary or HTML bodies for a coincidental embedded PDF signature.
    return data[:1024].lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"%PDF-")

def html_response(data):
    # Error endpoints may return a script, comment or UTF-16 HTML with 200.
    head=data[:4096]
    if head.startswith((b"\xff\xfe",b"\xfe\xff")):
        sample=head.decode("utf-16",errors="replace")
    else:
        sample=head.decode("utf-8-sig",errors="replace")
    sample=sample.lstrip()
    return sample.startswith("<!--") or bool(re.match(r"<(?:!doctype\s+html|!--|html|head|body|script|title|meta|iframe|div|p)(?:\s|>|/|--)",sample,re.I))

def extract_docx(data):
    # Read only the main WordprocessingML body. No relationships, external
    # files, macros, embedded objects or active content are opened/executed.
    ns="{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with checked_zip(data,5000) as z:
        if len([i for i in z.infolist() if i.filename=="word/document.xml"])!=1:
            raise ParseFailure("AMBIGUOUS_DOCUMENT_FORMAT")
        root=fromstring(z.read("word/document.xml"))
        body=root.find(ns+"body")
        if root.tag!=ns+"document" or body is None: raise ParseFailure("DOCX_PARSE_ERROR")
        lines=[]; chars=0
        for paragraph in body.iter(ns+"p"):
            raw="".join(n.text or "" for n in paragraph.iter(ns+"t"))
            if private_text(raw): return privacy_result("docx")
            line=safe_text(raw)
            chars+=len(line)+1
            if chars>MAX_TEXT: raise ParseFailure("TEXT_LIMIT")
            if line: lines.append(line)
    return {"format":"docx","units":[{"section":"document","text":"\n".join(lines)}],
            "warnings":["Word document layout and embedded content require review"]}

def actual_document_format(data, declared):
    # Recognize supported bytes, regardless of the declared supported suffix.
    # Unknown binary, legacy HWP and ambiguous containers are never indexed.
    if declared not in SUPPORTED: return declared
    if pdf_signature(data): return "pdf"
    if data.startswith(PNG_MAGIC): return "png"
    if data.startswith(b"\xff\xd8\xff"): return "jpeg" if declared=="jpeg" else "jpg"
    if data.startswith(b"HWP Document File V3.00"):
        raise ParseFailure("LEGACY_HWP_UNSUPPORTED")
    if data.startswith(OLE_MAGIC):
        try:
            with olefile.OleFileIO(io.BytesIO(data)) as doc:
                hwp=doc.exists("FileHeader") and doc.openstream("FileHeader").read(32).startswith(b"HWP Document File")
                xls=doc.exists("Workbook") or doc.exists("Book")
                if hwp and xls: raise ParseFailure("AMBIGUOUS_DOCUMENT_FORMAT")
                if hwp: return "hwp"
                if xls: return "xls"
        except ParseFailure: raise
        except Exception: pass
        # Keep the existing format-specific parser for damaged OLE files.
        if declared in ("hwp","xls"): return declared
        raise ParseFailure("UNRECOGNIZED_OLE_DOCUMENT")
    if data.startswith(b"PK"):
        with checked_zip(data,5000) as z:
            names={i.filename for i in z.infolist()}
            hwp=any(re.fullmatch(r"Contents/section\d+\.xml",name,re.I) for name in names)
            xls={"[Content_Types].xml","xl/workbook.xml"}.issubset(names)
            word={"[Content_Types].xml","word/document.xml"}.issubset(names)
            if sum((hwp,xls,word))>1: raise ParseFailure("AMBIGUOUS_DOCUMENT_FORMAT")
            if hwp: return "hwpx"
            if xls: return "xlsx"
            if word: return "docx"
            if declared=="zip": return "zip"
            # A mislabeled archive is recoverable only if it actually includes
            # supported documents. Archive extraction has tighter limits and
            # remains review-only; no generic binary-to-text conversion.
            if any(not i.is_dir() and i.filename.rsplit(".",1)[-1].lower() in SUPPORTED-{"zip","jpg","jpeg","png"} for i in z.infolist()):
                return "zip"
    return declared

def extract(data,filename,*,recover=False,archive_member=False):
    if len(data)>MAX_BYTES: raise ParseFailure("FILE_SIZE_LIMIT")
    ext=filename.rsplit(".",1)[-1].lower()
    if ext in SUPPORTED and private_text(filename): return privacy_result(ext)
    declared=ext
    # A download endpoint sometimes returns an HTML error with HTTP 200.
    # Never index it or persist its error-page body as an attachment.
    if html_response(data):
        raise ParseFailure("HTML_RESPONSE")
    ext=actual_document_format(data,ext)
    if archive_member and ext in ("zip","jpg","jpeg","png"): raise ParseFailure("ARCHIVE_MEMBER_UNSUPPORTED")
    if ext=="pdf" and not pdf_signature(data): raise ParseFailure("INVALID_PDF_SIGNATURE")
    if ext in ("hwp","xls") and not data.startswith(OLE_MAGIC): raise ParseFailure("INVALID_OLE_SIGNATURE")
    if ext in ("hwpx","xlsx","zip","docx") and not data.startswith(b"PK"): raise ParseFailure("INVALID_ZIP_SIGNATURE")
    fn={"pdf":lambda d:extract_pdf(d,recover=recover),"hwp":extract_hwp,"hwpx":extract_hwpx,"xls":lambda d:extract_sheet(d,"xls"),
        "xlsx":lambda d:extract_sheet(d,"xlsx"),"jpg":lambda d:extract_image(d,"jpg"),
        "jpeg":lambda d:extract_image(d,"jpeg"),"png":lambda d:extract_image(d,"png"),"docx":extract_docx,"zip":extract_archive}.get(ext)
    if not fn: raise ParseFailure("UNSUPPORTED_FORMAT")
    try: result=fn(data)
    except ParseFailure: raise
    except Exception as e:
        # Allowlisted coarse categories; never log original parser exception text.
        msg=str(e).lower()
        if "protect" in msg or "encrypt" in msg or "password" in msg: code="PROTECTED_DOCUMENT"
        elif "limit" in msg or "too large" in msg: code="DOCUMENT_LIMIT"
        elif "truncat" in msg or "partial" in msg: code="TRUNCATED_DOCUMENT"
        else: code=f"{ext.upper()}_PARSE_ERROR"
        raise ParseFailure(code) from None
    if result.get("status")=="privacy_review": return result
    text="\n\n".join(u["text"] + ("\n"+ "\n".join(grid_text(t["rows"]) for t in u.get("tables",[])) if ext in ("pdf","hwp") and u.get("tables") else "") for u in result["units"])
    if len(text)>MAX_TEXT: raise ParseFailure("TEXT_LIMIT")
    # Recovery and mismatched documents receive an additional conservative
    # text privacy check. Never promote an OCR review to an automatic OK.
    if (recover or ext!=declared) and private_text(text): return privacy_result(ext)
    result["text"]=text.strip()
    if ext!=declared: result["declared_format"]=declared
    result["status"]="review_required" if result["warnings"] else "ok"
    if not result["text"]: result["status"]="review_required"; result["warnings"].append("empty extraction")
    return result

if __name__ == "__main__":
    # Internal bounded worker protocol (no file paths or text logged).
    if len(sys.argv)!=3 or sys.argv[1]!="--pdf-ocr-worker": sys.exit(2)
    try:
        data=sys.stdin.buffer.read(MAX_BYTES+1)
        page_number=int(sys.argv[2])
        if len(data)>MAX_BYTES or not 1<=page_number<=MAX_PAGES: sys.exit(2)
        result=_render_pdf_page_ocr(data,page_number)
        if len(result)>MAX_TEXT: sys.exit(2)
        sys.stdout.buffer.write(result.encode("utf-8"))
    except Exception:
        sys.exit(1)

