"""One bounded cron run; fail closed when PostgreSQL isn't configured."""
import os
import sys

def job_args(env):
    if not env.get("DATABASE_URL"):
        raise ValueError("DATABASE_URL is required for scheduled runs")
    mode=env.get("CRAWLER_MODE","incremental")
    if mode not in ("incremental","backfill"):
        raise ValueError("CRAWLER_MODE must be incremental or backfill")
    args=["--store","postgres","--no-export","--attachment-retry-limit",env.get("CRAWLER_ATTACHMENT_RETRY_LIMIT","2")]
    if mode=="backfill":
        if env.get("CRAWLER_SINCE"):
            raise ValueError("remove CRAWLER_SINCE for full backfill")
        delay=env.get("CRAWLER_BACKFILL_DELAY","5")
        args.extend(["--backfill","--batch-pages",env.get("CRAWLER_BATCH_PAGES","2"),"--delay",delay])
    else:
        for flag,name,default in (("--pages","CRAWLER_PAGES","2"),("--limit","CRAWLER_LIMIT","40"),
                                  ("--retry-limit","CRAWLER_RETRY_LIMIT","5"),("--delay","CRAWLER_DELAY","2"),
                                  ("--recheck-minutes","CRAWLER_RECHECK_MINUTES","0"),
                                  ("--audit-limit","CRAWLER_AUDIT_LIMIT","2"),
                                  ("--audit-minutes","CRAWLER_AUDIT_MINUTES","1440")):
            args.extend([flag,env.get(name,default)])
        if env.get("CRAWLER_SINCE"):
            args.extend(["--since",env["CRAWLER_SINCE"]])
    return args

def main():
    try: args=job_args(os.environ)
    except ValueError as e:
        print(str(e),file=sys.stderr)
        return 2
    from crawler import main as crawl
    sys.argv=[sys.argv[0],*args]
    return crawl()

if __name__=="__main__": raise SystemExit(main())
