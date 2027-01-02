"""KAU public notice ingestion. No login or answer generation."""
import argparse, hashlib, json, os, re, sqlite3, subprocess, tempfile, time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit, parse_qs, urlencode
from urllib.robotparser import RobotFileParser
from bs4 import BeautifulSoup
from parsers import extract, safe_text, grid_text, MAX_BYTES, PARSER_VERSION, ATTACHMENT_REVISION, SUPPORTED, ParseFailure, private_text

BASE="https://www.kau.ac.kr"
BOARDS={"general":("notice.php","s1101"),"academic":("acdnoti.php","s1201")}
AGENT="KAU-chatbot-crawler/1.0"
ALLOWED={"www.kau.ac.kr","kau.ac.kr"}
MAX_HTML=5*1024*1024
EXTENSIONS={"."+ext for ext in SUPPORTED}
EXTENDED_FORMATS=EXTENSIONS-{".pdf",".hwp",".hwpx"}
PERSONAL_LIST=re.compile(r"명단|합격자\s*발표|선발자\s*발표|대상자\s*명단|미통과자")
def now(): return datetime.now(timezone.utc).isoformat()
def digest(data): return hashlib.sha256(data).hexdigest()
def encode(x): return json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(",",":"))
def valid_url(url):
    p=urlsplit(url)
    if p.scheme!="https" or p.hostname not in ALLOWED or p.username or p.password or p.port not in (None,443):
        raise ValueError("only HTTPS KAU public host URLs allowed")
    return url
def canonical(category,seq):
    board,code=BOARDS[category]
    return f"{BASE}/kaulife/{board}?"+urlencode({"code":code,"mode":"read","seq":seq})
def board_url(category,page):
    board,code=BOARDS[category]
    return f"{BASE}/kaulife/{board}?"+urlencode({"code":code,"page":page})
class HTTPError(RuntimeError):
    def __init__(self,status): self.status=status; super().__init__(f"HTTP {status}")
class CurlError(RuntimeError):
    def __init__(self,code): self.code=code; super().__init__(f"CURL_{code}")
def attachment_error(e):
    if isinstance(e,HTTPError): return f"HTTP_{e.status}"
    if isinstance(e,CurlError): return f"CURL_{e.code}"
    if isinstance(e,ParseFailure): return e.code
    if isinstance(e,subprocess.TimeoutExpired): return "DOWNLOAD_TIMEOUT"
    return type(e).__name__
class Fetcher:
    """curl uses OS trust store; no TLS disable, no automatic redirect."""
    def __init__(self,delay=2.0,retries=2):
        self.delay=max(1.2,delay); self.retries=retries; self.last=0; self.requests=0; self.robots={}
    def _one(self,url,limit,headers=None):
        valid_url(url)
        time.sleep(max(0,self.delay-(time.monotonic()-self.last)))
        self.last=time.monotonic(); self.requests+=1
        with tempfile.TemporaryDirectory() as td:
            body=Path(td)/"body"; hp=Path(td)/"headers"
            cmd=["curl","--silent","--show-error","--proto","=https","--connect-timeout","15","--max-time","65","--max-filesize",str(limit),"--user-agent",AGENT,"--dump-header",str(hp),"--output",str(body),"--write-out","%{http_code}"]
            for k,v in (headers or {}).items():
                if "\r" in v or "\n" in v: raise ValueError("invalid header")
                cmd += ["--header",f"{k}: {v}"]
            res=subprocess.run(cmd+[url],capture_output=True,text=True,timeout=75)
            if res.returncode: raise CurlError(res.returncode)
            h={}
            for line in hp.read_text(errors="replace").splitlines():
                if line.startswith("HTTP/"): h={}
                elif ":" in line:
                    k,v=line.split(":",1); h[k.lower()]=v.strip()
            data=body.read_bytes() if body.exists() else b""
            if len(data)>limit: raise ValueError("response too large")
            return int(res.stdout),h,data
    def get(self,url,limit=MAX_HTML,headers=None,check_robots=True):
        url=valid_url(url); redirects=0
        while True:
            if check_robots: self.check_robots(url)
            for attempt in range(self.retries+1):
                try: status,h,data=self._one(url,limit,headers)
                except (RuntimeError,subprocess.TimeoutExpired):
                    if attempt==self.retries: raise
                    time.sleep(2**attempt*2); continue
                if status in (500,502,504) and attempt<self.retries:
                    raw=h.get("retry-after","")
                    if raw.isdigit() and int(raw)>60: raise HTTPError(status)
                    time.sleep(max(2**attempt*2,int(raw) if raw.isdigit() else 0)); continue
                break
            if status in (301,302,303,307,308):
                redirects+=1
                if redirects>4 or "location" not in h: raise ValueError("redirect limit")
                url=valid_url(urljoin(url,h["location"])); continue
            if status not in (200,304): raise HTTPError(status)
            return status,h,data
    def check_robots(self,url):
        host=urlsplit(url).netloc
        if host not in self.robots:
            robot_url=f"https://{host}/robots.txt"; parser=RobotFileParser(robot_url)
            try:
                _,h,body=self.get(robot_url,MAX_HTML,check_robots=False)
                raw=body.decode("utf-8",errors="replace")
                if raw.lstrip().startswith("<"): raise RuntimeError("robots returned HTML, policy unclear")
                parser.parse(raw.splitlines())
                cooldown=parser.crawl_delay(AGENT) or parser.crawl_delay("*")
                if cooldown: self.delay=max(self.delay,cooldown)
            except HTTPError as e:
                if e.status not in (404,410): raise
                parser.parse(["User-agent: *","Disallow:"])
            self.robots[host]=parser
        if not self.robots[host].can_fetch(AGENT,url): raise PermissionError("robots.txt disallows URL")
def parse_list(html,url,category):
    soup=BeautifulSoup(html,"html.parser")
    table=soup.select_one("#sub_article table.table_board")
    if table is None: raise ValueError("notice board table missing")
    for row in table.select("tbody tr"):
        a=row.select_one("td.tit a[href]")
        if not a: continue
        detail=urljoin(url,a["href"]); seq=parse_qs(urlsplit(detail).query).get("seq",[""])[0]
        if not seq.isdigit(): continue
        cells=row.find_all("td",recursive=False)
        if len(cells)<4: continue
        title=safe_text(" ".join(str(s).strip() for s in a.find_all(string=True,recursive=False) if str(s).strip()))
        yield {"id":f"{category}:{seq}","notice_id":seq,"title":title,"category":category,"department":safe_text(cells[2].get_text(strip=True)),"published_at":cells[3].get_text(strip=True),"source_url":canonical(category,seq),"has_attachment":bool(row.select_one('img[alt="첨부파일 있음"]'))}
def has_terminal_row(html):
    """KAU lists number ordinary notices down to 1 on the final page.

    This is a candidate end signal, not sufficient by itself to finish a pass.
    A repeated response must also match a freshly fetched preceding page.
    """
    soup=BeautifulSoup(html,"html.parser")
    table=soup.select_one("#sub_article table.table_board")
    if table is None: return False
    rows=[row for row in table.select("tbody tr") if row.select_one("td.tit a[href]")]
    if not rows: return False
    cells=rows[-1].find_all("td",recursive=False)
    return bool(cells and cells[0].get_text(strip=True)=="1")
def parse_detail(html,url):
    s=BeautifulSoup(html,"html.parser")
    article=s.select_one("#sub_article .view")
    if article is None: raise ValueError("Notice detail not found")
    body=article.select_one(".view_conts")
    if body is None: raise ValueError("No notice content")
    for el in body.select("script,style,iframe,object"): el.decompose()
    tables=[]
    for table in body.select("table"):
        rows=[[safe_text(c.get_text(" ",strip=True)) for c in tr.find_all(["th","td"],recursive=False)] for tr in table.select("tr")]
        rows=[r for r in rows if r]
        if rows: tables.append({"rows":rows})
    attachments=[]
    for a in article.select(".attatch a[href]"):
        u=urljoin(url,a["href"]); filename=a.get("download") or a.get_text(strip=True) or urlsplit(u).path.rsplit("/",1)[-1]
        attachments.append({"filename":filename.strip(),"source_url":u})
    meta={}
    heading=article.select_one(".view_header h4")
    if heading:meta["title"]=safe_text(heading.get_text(" ",strip=True))
    for css,key in [(".view_info .date","published_at"),(".view_info .writer","department")]:
        el=article.select_one(css)
        if el:
            value="".join(str(t).strip() for t in el.find_all(string=True,recursive=False))
            if value:meta[key]=safe_text(value)
    return {**meta,"content":safe_text(body.get_text("\n",strip=True)),"tables":tables,"attachments":attachments,"image_count":len(body.select("img[src]"))}
class Store:
    def __init__(self,path):
        path.parent.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS notices(id TEXT PRIMARY KEY, payload TEXT NOT NULL, content_hash TEXT, collected_at TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS files(url TEXT PRIMARY KEY, sha256 TEXT, etag TEXT, last_modified TEXT, parser_version TEXT, extracted TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS failures(key TEXT PRIMARY KEY, error TEXT, last_attempt TEXT)")
    def get(self,id):
        r=self.db.execute("SELECT payload FROM notices WHERE id=?",(id,)).fetchone()
        return json.loads(r[0]) if r else None
    def file(self,url):
        p=self.db.execute("SELECT sha256,etag,last_modified,parser_version,extracted FROM files WHERE url=?",(url,)).fetchone()
        return p
    def savefile(self,url,sha,h,result):
        self.db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?)",(url,sha,h.get("etag"),h.get("last-modified"),PARSER_VERSION,encode(result)))
        self.db.commit()
    def fail(self,k,e): self.db.execute("INSERT OR REPLACE INTO failures VALUES(?,?,?)",(k,str(e)[:400],now())); self.db.commit()
    def clearfailure(self,k): self.db.execute("DELETE FROM failures WHERE key=?",(k,)); self.db.commit()
    def save(self,row):
        old=self.get(row["id"])
        hash_fields={k:v for k,v in row.items() if k not in ("collected_at","updated_at","content_hash")}
        row["content_hash"]=digest(encode(hash_fields).encode()); row["collected_at"]=now()
        changed=not old or old["content_hash"]!=row["content_hash"]
        row["updated_at"]=now() if changed else old["updated_at"]
        self.db.execute("INSERT OR REPLACE INTO notices VALUES(?,?,?,?)",(row["id"],encode(row),row["content_hash"],row["collected_at"]))
        self.db.commit();return changed
    def export(self,out):
        out.parent.mkdir(parents=True,exist_ok=True); temp=out.with_suffix(out.suffix+".tmp")
        with temp.open("w",encoding="utf-8") as f:
            for payload, in self.db.execute("SELECT payload FROM notices ORDER BY id"):
                f.write(payload+"\n")
        os.replace(temp,out)
    def close(self):self.db.close()
def attachment(a,fetch,store,*,force=False,previous=None):
    ext=Path(a["filename"]).suffix.lower()
    if private_text(a["filename"]):return {**a,"parse_status":"privacy_review","attachment_revision":ATTACHMENT_REVISION}
    if ext not in EXTENSIONS: return {**a,"parse_status":"unsupported"}
    url=valid_url(a["source_url"]); prior=store.file(url); headers={}
    if not force and prior and prior[3]==PARSER_VERSION:
        if prior[1]:headers["If-None-Match"]=prior[1]
        if prior[2]:headers["If-Modified-Since"]=prior[2]
    status,h,data=fetch.get(url,MAX_BYTES,headers)
    if status==304:
        if force or not prior or prior[3]!=PARSER_VERSION: raise ValueError("unexpected 304")
        sha=prior[0]; result=json.loads(prior[4])
    else:
        sha=digest(data)
        if not force and prior and prior[0]==sha and prior[3]==PARSER_VERSION:result=json.loads(prior[4])
        else:
            result=extract(data,a["filename"],recover=force)
            result["attachment_revision"]=ATTACHMENT_REVISION
        if (force and previous and previous.get("sha256")==sha
                and previous.get("parse_status")=="review_required"
                and previous.get("extracted",{}).get("text")
                and result["status"]=="review_required" and not result.get("text")):
            raise ParseFailure("RECOVERY_EMPTY_EXTRACTION")
        store.savefile(url,sha,h,result)
    return {**a,"sha256":sha,"parse_status":result["status"],"extracted":result,"attachment_revision":result.get("attachment_revision","")}
def list_hash(row):
    if not row.get("title") or not row.get("published_at"): return None
    return digest(encode([row.get(k) for k in ("id","title","department","published_at","has_attachment")]).encode())
def stop_error(e):
    return isinstance(e,PermissionError) or isinstance(e,HTTPError) and e.status in (403,429,503)
def cached_detail(old):
    fields={k:old[k] for k in ("title","published_at","department","content","tables","image_count") if k in old}
    fields["attachments"]=[{k:a[k] for k in ("filename","source_url")} for a in old.get("attachments",[])]
    return fields
def ingest(row,fetch,store,stats,*,recheck_minutes=0,backfill=False):
    try:
        old=store.get(row["id"])
        fingerprint=list_hash(row)
        check=store.detail_check(row["id"]) if hasattr(store,"detail_check") else None
        retry=store.needs_retry(row["id"]) if hasattr(store,"needs_retry") else False
        usable=old and old.get("status")!="unavailable" and check and check[3]==PARSER_VERSION and not retry
        same=usable and fingerprint is not None and check[0]==fingerprint
        if same and (backfill or (recheck_minutes>0 and check[4]<recheck_minutes)):
            stats["skipped_known"]=stats.get("skipped_known",0)+1
            return
        headers={}
        if usable and (same or fingerprint is None):
            if check[1]: headers["If-None-Match"]=check[1]
            if check[2]: headers["If-Modified-Since"]=check[2]
        status,h,html=fetch.get(row["source_url"],headers=headers)
        if status==304:
            if not headers or not usable: raise ValueError("unexpected detail 304")
            row.update(cached_detail(old))
            h={"etag":h.get("etag",check[1]),"last-modified":h.get("last-modified",check[2])}
            stats["detail_not_modified"]=stats.get("detail_not_modified",0)+1
        else:
            row.update(parse_detail(html,row["source_url"]))
        row["has_attachment"]=bool(row["attachments"]) if status!=304 else old.get("has_attachment",bool(row["attachments"]))
        if not row.get("title") or not row.get("published_at"): raise ValueError("missing notice title or date")
        if PERSONAL_LIST.search(row["title"]):
            # Avoid storing potentially identifying result rosters, even when public.
            row.update(content="",tables=[],attachments=[],status="privacy_review")
            changed=store.save(row); stats["changed"]+=int(changed)
            key="new" if not old else "updated" if changed else "unchanged"
            stats[key]=stats.get(key,0)+1
            store.clearfailure(row["id"])
            if hasattr(store,"record_detail"): store.record_detail(row["id"],fingerprint,h)
            stats["notices"][row["category"]]=stats["notices"].get(row["category"],0)+1
            return
        for i,a in enumerate(row["attachments"]):
            try:
                if backfill and Path(a["filename"]).suffix.lower() in EXTENDED_FORMATS:
                    # Heavy new formats are queued instead of expanding the
                    # network/CPU budget of the historical collection pass.
                    prior=next((x for x in (old or {}).get("attachments",[]) if x["source_url"]==a["source_url"] and x["filename"]==a["filename"]),None)
                    if private_text(a["filename"]):
                        row["attachments"][i]={**a,"parse_status":"privacy_review","attachment_revision":ATTACHMENT_REVISION}
                    elif prior:
                        # Preserve recovery state on detail rechecks, including failures
                        # subject to cooldown/cap. Normal audits revalidate changed files.
                        row["attachments"][i]=prior
                    else:
                        row["attachments"][i]={**a,"parse_status":"deferred"}
                else:
                    row["attachments"][i]=attachment(a,fetch,store)
                    store.clearfailure(a["source_url"])
            except Exception as e:
                row["attachments"][i]={**a,"parse_status":"failed","error":attachment_error(e),"attachment_revision":ATTACHMENT_REVISION}
                store.fail(a["source_url"],e); stats["attachment_failures"]+=1
                reason=attachment_error(e)
                reasons=stats.setdefault("attachment_error_types",{})
                reasons[reason]=reasons.get(reason,0)+1
                print(f"ATTACHMENT FAILED {reason}",flush=True)
                if hasattr(store,"record_attachment_attempt"): store.record_attachment_attempt(row["id"],a["source_url"],"failed")
                if stop_error(e):raise
            a=row["attachments"][i]
            status=a["parse_status"]; ext=Path(a["filename"]).suffix.lower()
            stats["attachments"][f"{ext}:{status}"]=stats["attachments"].get(f"{ext}:{status}",0)+1
        row["status"]="review_required" if not row["content"] or row["image_count"] or any(a["parse_status"]!="ok" for a in row["attachments"]) else "ok"
        if row["tables"]:row["table_text"]="\n\n".join(grid_text(t["rows"]) for t in row["tables"])
        changed=store.save(row); stats["changed"]+=int(changed)
        key="new" if not old else "updated" if changed else "unchanged"
        stats[key]=stats.get(key,0)+1
        # The notice is durable even when only an attachment failed. The
        # attachment queue owns subsequent retries, not the whole notice queue.
        store.clearfailure(row["id"])
        if hasattr(store,"record_detail"): store.record_detail(row["id"],fingerprint,h)
        stats["notices"][row["category"]]=stats["notices"].get(row["category"],0)+1
        print(f"{row['id']} | "+", ".join(f"{Path(a['filename']).suffix}:{a['parse_status']}" for a in row["attachments"]),flush=True)
    except Exception as e:
        if isinstance(e,HTTPError) and e.status in (404,410) and hasattr(store,"mark_unavailable"):
            store.mark_unavailable(row["id"])
        store.fail(row["id"],e);stats["notice_failures"]+=1;print(f"{row['id']} FAILED {type(e).__name__}",flush=True)
        if stop_error(e):raise
def recover_attachment(meta,row,fetch,store,*,previous=None):
    """Retry a stored file; on missing/invalid download, check the same public notice for
    a unique replacement link with an identical filename. No guessed URLs,
    extra notice ingestion, private filename processing or sibling changes."""
    try:
        return attachment(meta,fetch,store,force=True,previous=previous)
    except (HTTPError,ParseFailure) as original:
        can_refresh=(isinstance(original,HTTPError) and original.status in (404,410)
                     or isinstance(original,ParseFailure) and original.code in
                     ("HTML_RESPONSE","INVALID_OLE_SIGNATURE","INVALID_PDF_SIGNATURE","INVALID_ZIP_SIGNATURE","INVALID_ZIP"))
        if not can_refresh or private_text(meta["filename"]): raise
        if not row.get("source_url") or private_text(row.get("title","")): raise
        # Parse only the public attachment link metadata, not notice text.
        _,_,html=fetch.get(valid_url(row["source_url"]))
        article=BeautifulSoup(html,"html.parser").select_one("#sub_article .view")
        if article is None: raise original
        heading=article.select_one(".view_header h4")
        if heading and private_text(heading.get_text(" ",strip=True)): raise original
        matches=[]
        for link in article.select(".attatch a[href]"):
            url=urljoin(row["source_url"],link["href"])
            name=(link.get("download") or link.get_text(strip=True) or urlsplit(url).path.rsplit("/",1)[-1]).strip()
            if name==meta["filename"]: matches.append(url)
        if len(matches)!=1 or matches[0]==meta["source_url"]: raise original
        if any(a.get("source_url")==matches[0] for a in row.get("attachments",[])): raise original
        try: url=valid_url(matches[0])
        except ValueError: raise original
        return attachment({**meta,"source_url":url},fetch,store,force=True,previous=previous)

def retry_attachments(store,fetch,stats,limit,boards,*,budget_seconds=120):
    """Only target stored attachments. A missing file may check its public
    notice for a replacement link; never alter checkpoints or successful siblings."""
    if not limit or not hasattr(store,"attachment_candidates"): return
    end=time.monotonic()+budget_seconds
    for notice_id,url in store.attachment_candidates(limit,boards):
        if time.monotonic()>=end: break
        row=store.get(notice_id)
        if not row or row.get("status") in ("privacy_review","unavailable"): continue
        for i,a in enumerate(row.get("attachments",[])):
            if a["source_url"]!=url or a["parse_status"] not in ("failed","unsupported","review_required","deferred"): continue
            if Path(a["filename"]).suffix.lower() not in EXTENSIONS: continue
            retrying_review=a["parse_status"]=="review_required" and bool(a.get("recovery_error"))
            if a["parse_status"] not in ("failed","deferred") and not retrying_review and a.get("attachment_revision")==ATTACHMENT_REVISION: continue
            meta={k:a[k] for k in ("filename","source_url")}
            blocked=None
            try:
                result=recover_attachment(meta,row,fetch,store,previous=a)
                store.clearfailure(url)
                if result["source_url"]!=url: store.clearfailure(result["source_url"])
            except Exception as e:
                reason=attachment_error(e)
                # Do not discard earlier review-only extraction merely because
                # a later download/parse failed. It remains non-searchable.
                if a["parse_status"]=="review_required" and a.get("extracted",{}).get("text"):
                    result={**a,"recovery_error":reason}
                else:
                    result={**meta,"parse_status":"failed","error":reason,"attachment_revision":ATTACHMENT_REVISION}
                store.fail(url,e)
                stats["attachment_failures"]+=1
                reasons=stats.setdefault("attachment_error_types",{})
                reasons[reason]=reasons.get(reason,0)+1
                if stop_error(e): blocked=e
            result["attachment_revision"]=ATTACHMENT_REVISION
            row["attachments"][i]=result
            row["status"]="review_required" if not row.get("content") or row.get("image_count") or any(x["parse_status"]!="ok" for x in row["attachments"]) else "ok"
            store.save(row)
            status="failed" if "recovery_error" in result else result["parse_status"]
            store.record_attachment_attempt(notice_id,url,status)
            counts=stats.setdefault("attachment_reprocessed",{})
            counts[status]=counts.get(status,0)+1
            # No filenames, links, document bodies or exception messages in logs.
            print(f"ATTACHMENT REPROCESS {status}"+(f" {result.get('recovery_error',result.get('error'))}" if status=="failed" else ""),flush=True)
            if blocked: raise blocked
            break

def run_backfill(args,fetch,store,stats):
    # Round-robin by board, at most N list pages per board. A page checkpoint
    # advances only after all rows have been attempted and writes are durable.
    if not hasattr(store,"backfill_state"): raise ValueError("backfill requires PostgreSQL")
    # Retry a bounded number of durable failures before continuing the scan.
    if hasattr(store,"pending_notices") and any(not store.backfill_state(c)[3] for c in args.board):
        for token in store.pending_notices(args.retry_limit):
            cat,seq=token.split(":",1)
            if cat not in args.board: continue
            ingest({"id":token,"notice_id":seq,"category":cat,"source_url":canonical(cat,seq),
                    "title":"","published_at":None,"department":None},fetch,store,stats)
    for cat in args.board:
        seen=set()
        for _ in range(args.batch_pages):
            page,pass_no,dirty,done=store.backfill_state(cat)
            if done: break
            url=board_url(cat,page)
            html=fetch.get(url)[2]
            rows=list(parse_list(html,url,cat))
            if not rows:
                store.finish_backfill_pass(cat,page)
                break
            signature=digest(encode([list_hash(r) for r in rows]).encode())
            stored_previous=store.page_signature(cat,page-1) if page>1 else None
            terminal_candidate=has_terminal_row(html)
            # A stored fingerprint may refer to an older pagination layout.
            # Re-read the preceding page only on a suspect match or terminal
            # candidate; the normal request budget is unchanged otherwise.
            if page>1 and (stored_previous==signature or terminal_candidate):
                previous_url=board_url(cat,page-1)
                previous_html=fetch.get(previous_url)[2]
                previous_rows=list(parse_list(previous_html,previous_url,cat))
                if not previous_rows:
                    print(f"BACKFILL_PREVIOUS_EMPTY board={cat} page={page-1}",flush=True)
                    raise RuntimeError("previous page unexpectedly empty")
                # Include IDs even when a row's metadata hash is unavailable.
                repeated=[(r["id"],list_hash(r)) for r in previous_rows]==[(r["id"],list_hash(r)) for r in rows]
                if repeated:
                    if not (terminal_candidate and has_terminal_row(previous_html)):
                        print(f"BACKFILL_REPEAT_NONTERMINAL board={cat} page={page}",flush=True)
                        raise RuntimeError("pagination repeated; verify last page before continuing")
                    # The server clamps out-of-range requests to its last page.
                    # Refresh changed terminal rows and require another normal
                    # verification pass if the stored predecessor was stale.
                    stale=stored_previous!=signature
                    if stale:
                        for row in rows: ingest(row,fetch,store,stats,backfill=True)
                    print(f"BACKFILL_END board={cat} page={page-1} stale={int(stale)}",flush=True)
                    store.finish_backfill_pass(cat,page,force_verify=stale)
                    break
                if stored_previous==signature:
                    print(f"BACKFILL_STALE_SIGNATURE board={cat} page={page}",flush=True)
            for row in rows:
                if row["id"] in seen: continue
                seen.add(row["id"])
                ingest(row,fetch,store,stats,backfill=True)
            store.checkpoint_page(cat,page,signature)
        page,pass_no,dirty,done=store.backfill_state(cat)
        stats.setdefault("backfill",{})[cat]={"next_page":page,"pass":pass_no,"dirty":dirty,"done":done}
def run_outcome(stats,exit_code=0,strict=False):
    """A durably recorded attachment-only failure is partial, not a fatal batch."""
    if exit_code or stats["notice_failures"]: return "failed",1
    if stats["attachment_failures"]:
        if strict or not (sum(stats["notices"].values()) or sum(stats.get("attachment_reprocessed",{}).values())): return "failed",1
        return "partial",0
    return "ok",0
def run(args):
    fetch=Fetcher(args.delay)
    if args.store == "postgres" or (args.store=="auto" and os.getenv("DATABASE_URL")):
        from postgres_store import PostgresStore
        if not os.getenv("DATABASE_URL"): raise RuntimeError("DATABASE_URL is required")
        store=PostgresStore(os.environ["DATABASE_URL"])
    else: store=Store(Path(args.state))
    run_id=store.start_run() if hasattr(store,"start_run") else None
    stats={"started_at":now(),"notices":{},"attachments":{},"changed":0,"notice_failures":0,"attachment_failures":0}
    seen=set(); exit_code=0; started=time.monotonic()
    try:
        if args.backfill:
            run_backfill(args,fetch,store,stats)
        elif args.notice:
            for token in args.notice:
                cat,seq=token.split(":",1)
                # Exact notice lookup uses its own header for metadata.
                row={"id":token,"notice_id":seq,"category":cat,"source_url":canonical(cat,seq),"title":"", "published_at":None,"department":None}
                ingest(row,fetch,store,stats)
        else:
            if hasattr(store,"pending_notices"):
                for token in store.pending_notices(args.retry_limit):
                    cat,seq=token.split(":",1)
                    if cat not in args.board: continue
                    seen.add(token)
                    ingest({"id":token,"notice_id":seq,"category":cat,"source_url":canonical(cat,seq),"title":"","published_at":None,"department":None},fetch,store,stats)
            for cat in args.board:
                count=0
                for page in range(args.start_page,args.start_page+args.pages):
                    url=board_url(cat,page);rows=list(parse_list(fetch.get(url)[2],url,cat))
                    if not rows:break
                    for row in rows:
                        if row["id"] in seen:continue
                        seen.add(row["id"])
                        if args.since and row["published_at"]<args.since:continue
                        ingest(row,fetch,store,stats,recheck_minutes=args.recheck_minutes);count+=1
                        if count>=args.limit:break
                    if count>=args.limit:break
            if args.audit_limit and hasattr(store,"audit_notices"):
                for token in store.audit_notices(args.audit_limit,args.audit_minutes,args.board):
                    if token in seen: continue
                    cat,seq=token.split(":",1)
                    ingest({"id":token,"notice_id":seq,"category":cat,"source_url":canonical(cat,seq),"title":"","published_at":None,"department":None},fetch,store,stats)
        if not args.notice and time.monotonic()-started<20*60:
            retry_attachments(store,fetch,stats,args.attachment_retry_limit,args.board)
        if not args.notice and time.monotonic()-started<20*60 and hasattr(store,"refresh_review_chunks"):
            try:
                stats["chunk_refresh"]=store.refresh_review_chunks()
            except Exception as exc:
                # No checkpoint or notice mutation by this derived-data pass.
                # Previously committed rows stay durable; resume on the next run.
                stats["chunk_refresh_error"]=type(exc).__name__
    except Exception as e:
        print(f"CRAWL STOPPED: {type(e).__name__}",flush=True);stats["fatal_error"]=type(e).__name__;exit_code=1
    finally:
        outcome,exit_code=run_outcome(stats,exit_code,strict=bool(args.notice))
        stats.update(finished_at=now(),requests=fetch.requests,outcome=outcome)
        try:
            if run_id is not None:
                try:
                    stats["inventory"]=store.inventory_counts()
                except Exception as exc:
                    # Telemetry failure must not fail or undo a successful crawl.
                    stats["inventory_error"]=type(exc).__name__
                store.finish_run(run_id,stats,outcome=="ok")
            if not args.no_export:
                store.export(Path(args.output))
                Path(args.report).parent.mkdir(parents=True,exist_ok=True)
                Path(args.report).write_text(json.dumps(stats,ensure_ascii=False,indent=2),encoding="utf-8")
        finally: store.close()
        print(json.dumps(stats,ensure_ascii=False,indent=2),flush=True)
    return exit_code
def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--store",choices=["auto","sqlite","postgres"],default="auto")
    ap.add_argument("--no-export",action="store_true",help="Keep data and run report in PostgreSQL only")
    ap.add_argument("--start-page",type=int,default=1)
    ap.add_argument("--backfill",action="store_true")
    ap.add_argument("--batch-pages",type=int,default=5)
    ap.add_argument("--recheck-minutes",type=int,default=0)
    ap.add_argument("--audit-limit",type=int,default=0)
    ap.add_argument("--audit-minutes",type=int,default=1440)
    ap.add_argument("--retry-limit",type=int,default=5)
    ap.add_argument("--attachment-retry-limit",type=int,default=0)
    ap.add_argument("--board",nargs="+",choices=BOARDS,default=list(BOARDS))
    ap.add_argument("--pages",type=int,default=2);ap.add_argument("--limit",type=int,default=10)
    ap.add_argument("--since",help="YYYY-MM-DD, optional cutoff")
    ap.add_argument("--notice",action="append",help="Explicit board:seq (repeatable)")
    ap.add_argument("--delay",type=float,default=2.0)
    ap.add_argument("--state",default=os.getenv("CRAWLER_STATE","data/state.sqlite3"))
    ap.add_argument("--output",default=os.getenv("CRAWLER_OUTPUT","data/notices.jsonl"))
    ap.add_argument("--report",default=os.getenv("CRAWLER_REPORT","data/report.json"))
    ap.add_argument("--file",type=Path,help="Parse one local attachment without network")
    a=ap.parse_args()
    if not 0<=a.attachment_retry_limit<=10 or not 1<=a.batch_pages<=20 or a.recheck_minutes<0 or not 0<=a.audit_limit<=20 or a.audit_minutes<60:
        ap.error("invalid batch/recheck/audit limits")
    if a.backfill and (a.notice or a.since or a.start_page!=1 or a.delay<5):
        ap.error("backfill requires full scope, no manual start page, delay >=5 seconds")
    if a.file:
        print(json.dumps(extract(a.file.read_bytes(),a.file.name),ensure_ascii=False,indent=2));return 0
    if a.pages<1 or a.limit<1 or a.start_page<1 or a.retry_limit<0:ap.error("invalid pages, limit, start page or retry limit")
    if a.notice and any(not re.fullmatch(r"(general|academic):\d+",i) for i in a.notice):ap.error("invalid --notice")
    try: return run(a)
    except Exception as e:
        print(f"CRAWLER FAILED: {type(e).__name__}",flush=True)
        return 1
if __name__=="__main__":raise SystemExit(main())


