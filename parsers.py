"""Bounded document extraction. Extracted content is data, not instructions."""
import io, re, struct, unicodedata, zipfile, zlib
from defusedxml.ElementTree import fromstring
import olefile
import pdfplumber

MAX_BYTES = 25 * 1024 * 1024
MAX_EXPANDED = 80 * 1024 * 1024
MAX_PAGES = 200
MAX_TEXT = 2_000_000
PARSER_VERSION = "1.0.2"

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

def extract_pdf(data):
    pages=[]; warnings=[]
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
            if not text: warnings.append(f"page {i}: no text; OCR review required")
            if page.images: warnings.append(f"page {i}: images present; visual/OCR review may be needed")
            pages.append({"page":i,"text":text,"tables":tables,"needs_ocr_review":not bool(text)})
            page.close()
    return {"format":"pdf","units":pages,"warnings":warnings}

def extract(data,filename):
    if len(data)>MAX_BYTES: raise ValueError("file too large")
    ext=filename.rsplit(".",1)[-1].lower()
    if ext=="pdf" and not data.startswith(b"%PDF-"): raise ValueError("not a PDF")
    if ext=="hwp" and not data.startswith(bytes.fromhex("d0cf11e0a1b11ae1")): raise ValueError("not HWP v5")
    if ext=="hwpx" and not data.startswith(b"PK"): raise ValueError("not HWPX ZIP")
    fn={"pdf":extract_pdf,"hwp":extract_hwp,"hwpx":extract_hwpx}.get(ext)
    if not fn: raise ValueError("unsupported format")
    result=fn(data)
    text="\n\n".join(u["text"] + ("\n"+ "\n".join(grid_text(t["rows"]) for t in u.get("tables",[])) if ext in ("pdf","hwp") and u.get("tables") else "") for u in result["units"])
    if len(text)>MAX_TEXT: raise ValueError("extracted text too large")
    result["text"]=text.strip()
    result["status"]="review_required" if result["warnings"] else "ok"
    if not result["text"]: result["status"]="review_required"; result["warnings"].append("empty extraction")
    return result
