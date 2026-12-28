"""One bounded cron run; fail closed when PostgreSQL isn't configured."""
import os
import sys

def job_args(env):
    if not env.get("DATABASE_URL"):
        raise ValueError("DATABASE_URL is required for scheduled runs")
    args=["--store","postgres","--no-export"]
    for flag,name,default in (("--pages","CRAWLER_PAGES","2"),("--limit","CRAWLER_LIMIT","40"),
                              ("--retry-limit","CRAWLER_RETRY_LIMIT","5"),("--delay","CRAWLER_DELAY","2")):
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
