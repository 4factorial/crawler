"""Persistent PostgreSQL + pgvector ingestion and a model-neutral embedding handoff.

The crawler does not call an LLM or embedding API. AI workers read pending
chunks and write vectors with an optimistic hash check.
"""
import hashlib
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_SOURCE = "kau-main"
LOCK_KEY = 406621068
CHUNK_VERSION = "1"
CHUNK_REFRESH_POLICY = "review-safe-v1"
SCHEMA = r"""
CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS crawl;
CREATE TABLE IF NOT EXISTS crawl.notices (
    source_id text NOT NULL, notice_id text NOT NULL, category text NOT NULL,
    title text NOT NULL, source_url text NOT NULL, published_at text,
    status text NOT NULL, content_hash text NOT NULL, payload jsonb NOT NULL,
    collected_at timestamptz NOT NULL, updated_at timestamptz NOT NULL,
    PRIMARY KEY(source_id, notice_id)
);
CREATE INDEX IF NOT EXISTS crawl_notice_date_idx ON crawl.notices(source_id,category,published_at);
CREATE TABLE IF NOT EXISTS crawl.files (
    source_id text NOT NULL, url text NOT NULL, sha256 text NOT NULL,
    etag text, last_modified text, parser_version text NOT NULL, extracted jsonb NOT NULL,
    PRIMARY KEY(source_id,url)
);
CREATE TABLE IF NOT EXISTS crawl.failures (
    source_id text NOT NULL, key text NOT NULL, error text NOT NULL,
    last_attempt timestamptz NOT NULL DEFAULT now(), retry_count integer NOT NULL DEFAULT 1,
    PRIMARY KEY(source_id,key)
);
CREATE TABLE IF NOT EXISTS crawl.chunks (
    source_id text NOT NULL, notice_id text NOT NULL, chunk_id text NOT NULL,
    origin text NOT NULL, source_url text NOT NULL, locator text NOT NULL,
    body text NOT NULL, content_hash text NOT NULL,
    PRIMARY KEY(source_id,notice_id,chunk_id),
    FOREIGN KEY(source_id,notice_id) REFERENCES crawl.notices(source_id,notice_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS crawl.embeddings (
    source_id text NOT NULL, notice_id text NOT NULL, chunk_id text NOT NULL,
    model text NOT NULL, dimension integer NOT NULL, content_hash text NOT NULL,
    embedding vector NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (dimension > 0 AND vector_dims(embedding) = dimension),
    PRIMARY KEY(source_id,notice_id,chunk_id,model,dimension),
    FOREIGN KEY(source_id,notice_id,chunk_id) REFERENCES crawl.chunks(source_id,notice_id,chunk_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS crawl_embedding_model_idx ON crawl.embeddings(model,dimension);
CREATE TABLE IF NOT EXISTS crawl.detail_checks (
    source_id text NOT NULL, notice_id text NOT NULL, list_hash text,
    etag text, last_modified text, parser_version text NOT NULL,
    checked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(source_id,notice_id)
);
CREATE TABLE IF NOT EXISTS crawl.backfill_progress (
    source_id text NOT NULL, category text NOT NULL,
    next_page integer NOT NULL DEFAULT 1, pass_no integer NOT NULL DEFAULT 1,
    dirty boolean NOT NULL DEFAULT false, done boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(source_id,category)
);
CREATE TABLE IF NOT EXISTS crawl.backfill_pages (
    source_id text NOT NULL, category text NOT NULL, page integer NOT NULL,
    signature text NOT NULL,
    PRIMARY KEY(source_id,category,page)
);
CREATE TABLE IF NOT EXISTS crawl.attachment_attempts (
    source_id text NOT NULL, notice_id text NOT NULL, url text NOT NULL,
    revision text NOT NULL, attempts integer NOT NULL DEFAULT 1,
    last_attempt timestamptz NOT NULL DEFAULT now(), status text NOT NULL,
    PRIMARY KEY(source_id,notice_id,url,revision)
);
CREATE TABLE IF NOT EXISTS crawl.chunk_refresh_progress (
    source_id text NOT NULL, policy text NOT NULL,
    last_notice_id text NOT NULL DEFAULT '', done boolean NOT NULL DEFAULT false,
    PRIMARY KEY(source_id,policy)
);
CREATE TABLE IF NOT EXISTS crawl.runs (
    run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, source_id text NOT NULL,
    started_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
    status text NOT NULL DEFAULT 'running', stats jsonb
);
"""

def stable_hash(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()

def split_text(text, size=850, overlap=100):
    if not 0 <= overlap < size:
        raise ValueError("invalid chunk size/overlap")
    text=(text or "").strip()
    if not text:
        return
    for start in range(0,len(text),size-overlap):
        yield text[start:start+size]
        if start+size>=len(text):
            break

def make_chunks(row):
    """Review-only notices can expose conservatively screened, independent text.
    Privacy/unavailable/failed notices remain completely excluded."""
    from parsers import private_text
    status=row.get("status")
    if status not in ("ok","review_required"): return []
    review=status=="review_required"
    def sensitive(value):
        if isinstance(value,str): return private_text(value)
        if isinstance(value,list): return any(sensitive(v) for v in value)
        if isinstance(value,dict): return any(sensitive(v) for v in value.values())
        return False
    # Do not expose any part of a review notice whose parent context has
    # privacy hints, including table cells and already masked identifiers.
    if review and any(sensitive(row.get(k)) for k in ("title","content","tables","table_text")):
        return []
    chunks=[]
    def add(origin, url, locator, text):
        for i,body in enumerate(split_text(text)):
            identity=stable_hash([origin,url,locator,i])[:32]
            # Preserve existing IDs/hashes; unchanged embeddings stay usable.
            content=f"{row.get('title','')}\n{body}".strip()
            chunks.append((identity,origin,url,locator,content,stable_hash([CHUNK_VERSION,content])))
    add("notice",row["source_url"],"body",row.get("content",""))
    for a in row.get("attachments",[]):
        if a.get("parse_status")!="ok": continue
        extracted=a.get("extracted",{})
        # The attachment itself must be OK and pass the additional privacy
        # gate for newly eligible notices. Never use review-only extraction.
        if review and (sensitive(a.get("filename")) or sensitive(extracted)): continue
        for i,u in enumerate(extracted.get("units",[])):
            locator=str(u.get("page",u.get("section",i+1)))
            text=u.get("text","")
            if extracted.get("format") in ("pdf","hwp"):
                tables=["\n".join(" | ".join(map(str,r)) for r in t.get("rows",[])) for t in u.get("tables",[])]
                text+="\n"+"\n".join(tables)
            add("attachment",a["source_url"],locator,text)
    return list({c[0]:c for c in chunks}.values())

def vector_literal(values):
    v=[float(x) for x in values]
    if not v or len(v)>16000 or not all(math.isfinite(x) for x in v) or not any(v):
        raise ValueError("expected finite nonzero vector")
    return "["+",".join(map(str,v))+"]"

class PostgresStore:
    def __init__(self, dsn, source_id=DEFAULT_SOURCE, *, lock=True):
        import psycopg
        from psycopg.types.json import Jsonb
        self.json=Jsonb
        self.source_id=source_id
        self.db=psycopg.connect(dsn,autocommit=True,connect_timeout=15)
        try:
            if lock and not self.db.execute("SELECT pg_try_advisory_lock(%s)",(LOCK_KEY,)).fetchone()[0]:
                raise RuntimeError("another crawler holds the database lock")
            with self.db.transaction():
                for sql in SCHEMA.split(";"):
                    if sql.strip(): self.db.execute(sql)
        except BaseException:
            self.db.close()
            raise
    def get(self,id):
        r=self.db.execute("SELECT payload FROM crawl.notices WHERE source_id=%s AND notice_id=%s",(self.source_id,id)).fetchone()
        return r[0] if r else None
    def file(self,url):
        r=self.db.execute("SELECT sha256,etag,last_modified,parser_version,extracted FROM crawl.files WHERE source_id=%s AND url=%s",(self.source_id,url)).fetchone()
        return (*r[:4],json.dumps(r[4],ensure_ascii=False)) if r else None
    def savefile(self,url,sha,h,result):
        self.db.execute("""INSERT INTO crawl.files VALUES(%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(source_id,url) DO UPDATE SET sha256=excluded.sha256,etag=excluded.etag,
        last_modified=excluded.last_modified,parser_version=excluded.parser_version,extracted=excluded.extracted""",
        (self.source_id,url,sha,h.get("etag"),h.get("last-modified"),self.parser_version,self.json(result)))
    @property
    def parser_version(self):
        from parsers import PARSER_VERSION
        return PARSER_VERSION
    def fail(self,k,e):
        # Keep error category, not raw URLs, extracted text or DB credentials.
        self.db.execute("""INSERT INTO crawl.failures(source_id,key,error) VALUES(%s,%s,%s)
        ON CONFLICT(source_id,key) DO UPDATE SET error=excluded.error,last_attempt=now(),
        retry_count=crawl.failures.retry_count+1""",(self.source_id,k,type(e).__name__))
    def clearfailure(self,k):
        self.db.execute("DELETE FROM crawl.failures WHERE source_id=%s AND key=%s",(self.source_id,k))
    def retire_legacy_attachment_failure(self,id):
        # v3.0 recorded attachment-only errors against a successfully saved notice.
        # Remove only the narrow legacy signature, BEFORE changing collected_at.
        self.db.execute("""DELETE FROM crawl.failures f WHERE f.source_id=%s AND f.key=%s
        AND f.error='RuntimeError' AND EXISTS (
          SELECT 1 FROM crawl.notices n
          CROSS JOIN LATERAL jsonb_array_elements(COALESCE(n.payload->'attachments','[]'::jsonb)) a
          WHERE n.source_id=f.source_id AND n.notice_id=f.key AND a->>'parse_status'='failed'
          AND f.last_attempt BETWEEN n.collected_at AND n.collected_at+interval '2 seconds')""",
        (self.source_id,id))
    def pending_notices(self,limit):
        return [r[0] for r in self.db.execute("""SELECT f.key FROM crawl.failures f
        WHERE f.source_id=%s AND f.key ~ '^(general|academic):[0-9]+$'
        AND NOT (f.error='RuntimeError' AND EXISTS (
          SELECT 1 FROM crawl.notices n
          CROSS JOIN LATERAL jsonb_array_elements(COALESCE(n.payload->'attachments','[]'::jsonb)) a
          WHERE n.source_id=f.source_id AND n.notice_id=f.key AND a->>'parse_status'='failed'
          AND f.last_attempt BETWEEN n.collected_at AND n.collected_at+interval '2 seconds'))
        ORDER BY f.last_attempt LIMIT %s""",(self.source_id,limit))]
    def attachment_candidates(self,limit,boards):
        from parsers import ATTACHMENT_REVISION, SUPPORTED
        # A bounded selection from existing rows; no full recrawl or checkpoint write.
        return self.db.execute("""SELECT n.notice_id,a->>'source_url'
        FROM crawl.notices n
        CROSS JOIN LATERAL jsonb_array_elements(COALESCE(n.payload->'attachments','[]'::jsonb)) a
        LEFT JOIN crawl.attachment_attempts t ON t.source_id=n.source_id
          AND t.notice_id=n.notice_id AND t.url=a->>'source_url' AND t.revision=%s
        WHERE n.source_id=%s AND n.category=ANY(%s::text[])
        AND n.status NOT IN ('privacy_review','unavailable')
        AND a->>'source_url' IS NOT NULL
        AND lower(regexp_replace(a->>'filename','^.*[.]',''))=ANY(%s::text[])
        AND (((a->>'parse_status'='failed' OR (a->>'parse_status'='review_required' AND COALESCE(a->>'recovery_error','')<>''))
              AND COALESCE(t.attempts,0)<3
              AND (t.last_attempt IS NULL OR t.last_attempt<now()-interval '24 hours'))
          OR a->>'parse_status'='deferred'
          OR (a->>'parse_status' IN ('unsupported','review_required')
              AND (COALESCE(a->>'attachment_revision','') NOT IN (%s,'3','4')
                   OR (a->>'parse_status'='unsupported' AND COALESCE(a->>'attachment_revision','') IN ('3','4') AND lower(regexp_replace(a->>'filename','^.*[.]',''))='docx'))
              AND t.last_attempt IS NULL))
        ORDER BY CASE
          WHEN (a->>'parse_status'='failed' OR (a->>'parse_status'='review_required' AND COALESCE(a->>'recovery_error','')<>'')) AND COALESCE(a->>'error',a->>'recovery_error','') NOT IN ('HTTP_404','HTTP_410','CURL_63') THEN 0
          WHEN lower(regexp_replace(a->>'filename','^.*[.]','')) IN ('pdf','hwp','hwpx') AND a->>'parse_status'='review_required' THEN 1
          WHEN a->>'parse_status' IN ('deferred','unsupported','review_required') THEN 2
          ELSE 3 END,
          t.last_attempt NULLS FIRST,n.notice_id,a->>'source_url' LIMIT %s""",
        (ATTACHMENT_REVISION,self.source_id,list(boards),sorted(SUPPORTED),ATTACHMENT_REVISION,limit)).fetchall()
    def record_attachment_attempt(self,notice_id,url,status):
        from parsers import ATTACHMENT_REVISION
        self.db.execute("""INSERT INTO crawl.attachment_attempts(source_id,notice_id,url,revision,status)
        VALUES(%s,%s,%s,%s,%s) ON CONFLICT(source_id,notice_id,url,revision)
        DO UPDATE SET attempts=crawl.attachment_attempts.attempts+1,last_attempt=now(),status=excluded.status""",
        (self.source_id,notice_id,url,ATTACHMENT_REVISION,status))
    def detail_check(self,id):
        return self.db.execute("""SELECT list_hash,etag,last_modified,parser_version,
        EXTRACT(EPOCH FROM (now()-checked_at))/60 FROM crawl.detail_checks
        WHERE source_id=%s AND notice_id=%s""",(self.source_id,id)).fetchone()
    def record_detail(self,id,list_hash,headers):
        self.db.execute("""INSERT INTO crawl.detail_checks
        (source_id,notice_id,list_hash,etag,last_modified,parser_version)
        VALUES(%s,%s,%s,%s,%s,%s)
        ON CONFLICT(source_id,notice_id) DO UPDATE SET
        list_hash=COALESCE(excluded.list_hash,crawl.detail_checks.list_hash),
        etag=excluded.etag,last_modified=excluded.last_modified,
        parser_version=excluded.parser_version,checked_at=now()""",
        (self.source_id,id,list_hash,headers.get("etag"),headers.get("last-modified"),self.parser_version))
    def needs_retry(self,id):
        self.retire_legacy_attachment_failure(id)
        return bool(self.db.execute("SELECT 1 FROM crawl.failures WHERE source_id=%s AND key=%s",(self.source_id,id)).fetchone())
    def audit_notices(self,limit,minutes,boards):
        return [r[0] for r in self.db.execute("""SELECT n.notice_id FROM crawl.notices n
        LEFT JOIN crawl.detail_checks c USING(source_id,notice_id)
        WHERE n.source_id=%s AND n.category=ANY(%s::text[])
        AND COALESCE(c.checked_at,n.collected_at)<now()-(%s * interval '1 minute')
        ORDER BY COALESCE(c.checked_at,n.collected_at),n.notice_id LIMIT %s""",
        (self.source_id,list(boards),minutes,limit))]
    def backfill_state(self,category):
        self.db.execute("""INSERT INTO crawl.backfill_progress(source_id,category)
        VALUES(%s,%s) ON CONFLICT DO NOTHING""",(self.source_id,category))
        return self.db.execute("""SELECT next_page,pass_no,dirty,done FROM crawl.backfill_progress
        WHERE source_id=%s AND category=%s""",(self.source_id,category)).fetchone()
    def page_signature(self,category,page):
        r=self.db.execute("""SELECT signature FROM crawl.backfill_pages
        WHERE source_id=%s AND category=%s AND page=%s""",(self.source_id,category,page)).fetchone()
        return r[0] if r else None
    def checkpoint_page(self,category,page,signature):
        with self.db.transaction():
            next_page,pass_no,dirty,done=self.backfill_state(category)
            if done or next_page!=page: raise RuntimeError("backfill checkpoint mismatch")
            old=self.page_signature(category,page)
            dirty=dirty or (pass_no>1 and old!=signature)
            self.db.execute("""INSERT INTO crawl.backfill_pages VALUES(%s,%s,%s,%s)
            ON CONFLICT(source_id,category,page) DO UPDATE SET signature=excluded.signature""",
            (self.source_id,category,page,signature))
            self.db.execute("""UPDATE crawl.backfill_progress SET next_page=%s,dirty=%s,updated_at=now()
            WHERE source_id=%s AND category=%s""",(page+1,dirty,self.source_id,category))
    def finish_backfill_pass(self,category,page,*,force_verify=False):
        with self.db.transaction():
            next_page,pass_no,dirty,done=self.backfill_state(category)
            if done or next_page!=page: raise RuntimeError("backfill checkpoint mismatch")
            extra=self.db.execute("""SELECT 1 FROM crawl.backfill_pages WHERE source_id=%s
            AND category=%s AND page>=%s LIMIT 1""",(self.source_id,category,page)).fetchone()
            complete=pass_no>1 and not dirty and not extra and not force_verify
            self.db.execute("DELETE FROM crawl.backfill_pages WHERE source_id=%s AND category=%s AND page>=%s",
            (self.source_id,category,page))
            self.db.execute("""UPDATE crawl.backfill_progress SET next_page=%s,pass_no=%s,dirty=false,
            done=%s,updated_at=now() WHERE source_id=%s AND category=%s""",
            (page if complete else 1,pass_no if complete else pass_no+1,complete,self.source_id,category))
            return complete
    def save(self,row):
        row["source_id"]=self.source_id
        # Avoid storing stale table_text from a prior version.
        fields={k:v for k,v in row.items() if k not in ("collected_at","updated_at","content_hash")}
        row["content_hash"]=stable_hash(fields)
        row["collected_at"]=datetime.now(timezone.utc).isoformat()
        with self.db.transaction():
            old=self.get(row["id"])
            self.retire_legacy_attachment_failure(row["id"])
            changed=not old or old["content_hash"]!=row["content_hash"]
            row["updated_at"]=row["collected_at"] if changed else old["updated_at"]
            self.db.execute("""INSERT INTO crawl.notices VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(source_id,notice_id) DO UPDATE SET category=excluded.category,title=excluded.title,
            source_url=excluded.source_url,published_at=excluded.published_at,status=excluded.status,
            content_hash=excluded.content_hash,payload=excluded.payload,collected_at=excluded.collected_at,
            updated_at=excluded.updated_at""",(self.source_id,row["id"],row["category"],row["title"],
            row["source_url"],row.get("published_at"),row["status"],row["content_hash"],self.json(row),
            row["collected_at"],row["updated_at"]))
            chunks=make_chunks(row)
            ids=[c[0] for c in chunks]
            self.db.execute("DELETE FROM crawl.chunks WHERE source_id=%s AND notice_id=%s AND NOT(chunk_id=ANY(%s::text[]))",(self.source_id,row["id"],ids))
            for c in chunks:
                self.db.execute("""INSERT INTO crawl.chunks VALUES(%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT(source_id,notice_id,chunk_id) DO UPDATE SET origin=excluded.origin,
                source_url=excluded.source_url,locator=excluded.locator,body=excluded.body,
                content_hash=excluded.content_hash WHERE crawl.chunks.content_hash<>excluded.content_hash""",
                (self.source_id,row["id"],*c))
            self.db.execute("""DELETE FROM crawl.embeddings e USING crawl.chunks c
            WHERE e.source_id=c.source_id AND e.notice_id=c.notice_id AND e.chunk_id=c.chunk_id
            AND e.content_hash<>c.content_hash AND c.source_id=%s AND c.notice_id=%s""",(self.source_id,row["id"]))
        return changed
    def refresh_review_chunks(self,limit=500,budget_seconds=45):
        """Add only missing derived chunks for legacy review notices.
        A separate durable cursor is committed with each row, without changing
        notice payloads, original timestamps, attachments or crawler checkpoints."""
        if not 1<=limit<=500: raise ValueError("invalid refresh limit")
        stats={"scanned":0,"chunks_added":0,"done":False}
        deadline=time.monotonic()+budget_seconds
        with self.db.transaction():
            self.db.execute("""INSERT INTO crawl.chunk_refresh_progress(source_id,policy)
                VALUES(%s,%s) ON CONFLICT DO NOTHING""",(self.source_id,CHUNK_REFRESH_POLICY))
        while stats["scanned"]<limit and time.monotonic()<deadline:
            with self.db.transaction():
                self.db.execute("SET LOCAL statement_timeout = '10s'")
                cursor,done=self.db.execute("""SELECT last_notice_id,done FROM crawl.chunk_refresh_progress
                    WHERE source_id=%s AND policy=%s FOR UPDATE""",(self.source_id,CHUNK_REFRESH_POLICY)).fetchone()
                if done:
                    stats["done"]=True
                    break
                candidate=self.db.execute("""SELECT notice_id,payload FROM crawl.notices
                    WHERE source_id=%s AND status='review_required' AND notice_id>%s
                    ORDER BY notice_id LIMIT 1 FOR UPDATE""",(self.source_id,cursor)).fetchone()
                if not candidate:
                    self.db.execute("""UPDATE crawl.chunk_refresh_progress SET done=true
                        WHERE source_id=%s AND policy=%s""",(self.source_id,CHUNK_REFRESH_POLICY))
                    stats["done"]=True
                    break
                nid,row=candidate
                added=0
                for chunk in make_chunks(row):
                    result=self.db.execute("""INSERT INTO crawl.chunks VALUES(%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT DO NOTHING""",(self.source_id,nid,*chunk))
                    added+=result.rowcount
                self.db.execute("""UPDATE crawl.chunk_refresh_progress SET last_notice_id=%s
                    WHERE source_id=%s AND policy=%s""",(nid,self.source_id,CHUNK_REFRESH_POLICY))
            stats["scanned"]+=1
            stats["chunks_added"]+=added
        return stats
    def mark_unavailable(self,id):
        old=self.get(id)
        if old:
            old.update(status="unavailable",content="",tables=[],attachments=[])
            old.pop("table_text",None)
            self.save(old)
    def export(self,out):
        out.parent.mkdir(parents=True,exist_ok=True)
        temp=out.with_suffix(out.suffix+".tmp")
        with temp.open("w",encoding="utf-8") as f, self.db.cursor() as cur:
            cur.execute("SELECT payload FROM crawl.notices ORDER BY source_id,notice_id")
            for (payload,) in cur: f.write(json.dumps(payload,ensure_ascii=False)+"\n")
        temp.replace(out)
    def inventory_counts(self):
        """Read-only aggregate snapshot; no title, filename, URL or body returned."""
        with self.db.transaction():
            self.db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            self.db.execute("SET LOCAL statement_timeout = '10s'")
            notices=self.db.execute("""SELECT category, count(*),
                count(*) FILTER (WHERE status='ok'),
                count(*) FILTER (WHERE status='review_required'),
                count(*) FILTER (WHERE status='privacy_review'),
                count(*) FILTER (WHERE status='unavailable')
                FROM crawl.notices WHERE source_id=%s AND category IN ('general','academic')
                GROUP BY category""",(self.source_id,)).fetchall()
            attachments=self.db.execute("""SELECT n.category, count(*),
                count(*) FILTER (WHERE a->>'parse_status'='ok'),
                count(*) FILTER (WHERE a->>'parse_status'='ok' AND btrim(COALESCE(a#>>'{extracted,text}',''))<>''),
                count(*) FILTER (WHERE a->>'parse_status'='review_required'),
                count(*) FILTER (WHERE a->>'parse_status'='review_required' AND btrim(COALESCE(a#>>'{extracted,text}',''))<>''),
                count(*) FILTER (WHERE a->>'parse_status'='failed'),
                count(*) FILTER (WHERE a->>'parse_status'='deferred'),
                count(*) FILTER (WHERE a->>'parse_status'='unsupported'),
                count(*) FILTER (WHERE a->>'parse_status'='privacy_review')
                FROM crawl.notices n
                CROSS JOIN LATERAL jsonb_array_elements(COALESCE(n.payload->'attachments','[]'::jsonb)) a
                WHERE n.source_id=%s AND n.category IN ('general','academic') GROUP BY n.category""",(self.source_id,)).fetchall()
            indexed=self.db.execute("""SELECT n.category,count(DISTINCT n.notice_id),
                count(DISTINCT n.notice_id) FILTER (WHERE c.origin='notice'),
                count(DISTINCT n.notice_id) FILTER (WHERE n.status='review_required')
                FROM crawl.notices n JOIN crawl.chunks c USING(source_id,notice_id)
                WHERE n.source_id=%s AND n.category IN ('general','academic') GROUP BY n.category""",(self.source_id,)).fetchall()
        notice_keys=("total","ok","review_required","privacy_review","unavailable")
        attachment_keys=("total","ok","ok_with_text","review_required","review_with_text","failed","deferred","unsupported","privacy_review")
        result={"notices":{b:dict.fromkeys(notice_keys,0) for b in ("general","academic")},
                "attachments":{b:dict.fromkeys(attachment_keys,0) for b in ("general","academic")},
                "notices_with_chunks":dict.fromkeys(("general","academic"),0),
                "notices_with_body_chunks":dict.fromkeys(("general","academic"),0),
                "review_notices_with_chunks":dict.fromkeys(("general","academic"),0)}
        for board,*counts in notices: result["notices"][board]=dict(zip(notice_keys,counts))
        for board,*counts in attachments: result["attachments"][board]=dict(zip(attachment_keys,counts))
        for board,count,body_count,review_count in indexed:
            result["notices_with_chunks"][board]=count
            result["notices_with_body_chunks"][board]=body_count
            result["review_notices_with_chunks"][board]=review_count
        return result

    def start_run(self):
        self.db.execute("UPDATE crawl.runs SET status='interrupted',finished_at=now() WHERE source_id=%s AND status='running'",(self.source_id,))
        return self.db.execute("INSERT INTO crawl.runs(source_id) VALUES(%s) RETURNING run_id",(self.source_id,)).fetchone()[0]
    def finish_run(self,run_id,stats,ok):
        self.db.execute("UPDATE crawl.runs SET finished_at=now(),status=%s,stats=%s WHERE run_id=%s",("ok" if ok else "partial" if stats.get("outcome")=="partial" else "failed",self.json(stats),run_id))
    def pending_chunks(self,model,dimension,limit=100):
        return self.db.execute("""SELECT c.source_id,c.notice_id,c.chunk_id,c.content_hash,c.body
        FROM crawl.chunks c LEFT JOIN crawl.embeddings e ON (e.source_id,e.notice_id,e.chunk_id,e.model,e.dimension)
        =(c.source_id,c.notice_id,c.chunk_id,%s,%s) AND e.content_hash=c.content_hash
        WHERE e.chunk_id IS NULL ORDER BY c.source_id,c.notice_id,c.chunk_id LIMIT %s""",(model,dimension,limit)).fetchall()
    def put_embedding(self,source_id,notice_id,chunk_id,content_hash,model,values):
        values=list(values); literal=vector_literal(values)
        # Lock the chunk so a concurrent crawler cannot replace it during this write.
        with self.db.transaction():
            row=self.db.execute("""SELECT content_hash FROM crawl.chunks WHERE source_id=%s AND notice_id=%s AND chunk_id=%s FOR UPDATE""",(source_id,notice_id,chunk_id)).fetchone()
            if not row or row[0]!=content_hash: return False
            self.db.execute("""INSERT INTO crawl.embeddings(source_id,notice_id,chunk_id,model,dimension,content_hash,embedding)
            VALUES(%s,%s,%s,%s,%s,%s,%s::vector)
            ON CONFLICT(source_id,notice_id,chunk_id,model,dimension) DO UPDATE SET
            content_hash=excluded.content_hash,embedding=excluded.embedding,updated_at=now()""",
            (source_id,notice_id,chunk_id,model,len(values),content_hash,literal))
        return True
    def search(self,model,values,limit=10):
        values=list(values); literal=vector_literal(values)
        return self.db.execute("""SELECT c.source_id,c.notice_id,c.source_url,c.locator,c.body,
        1-(e.embedding <=> %s::vector) AS similarity
        FROM crawl.embeddings e JOIN crawl.chunks c USING(source_id,notice_id,chunk_id)
        WHERE e.model=%s AND e.dimension=%s AND e.content_hash=c.content_hash
        ORDER BY e.embedding <=> %s::vector LIMIT %s""",(literal,model,len(values),literal,limit)).fetchall()
    def close(self): self.db.close()


