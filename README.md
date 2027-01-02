# KAU public notice crawler
예선용 독립 크롤러. 일반공지·학사공지 공개 본문과 PDF/HWP/HWPX 첨부를 수집하고 JSONL로 내보냅니다. **정확도 > 속도 > 비용**을 우선합니다. 기존 PoC 기반이며 심사용 챗봇 API 규격, 임베딩, AI 답변 생성 및 팀 DB 연동은 별도입니다.

## 실행
Python 3.12, curl 및 OS CA 인증서 필요. 별도 API 키는 사용하지 않습니다.

```sh
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt xlwt==1.3.0
python -m unittest -v test_crawler
# 실제 사이트 검증은 작은 범위부터 (기본 요청 간격 2초)
python crawler.py --pages 1 --limit 4
# 최신 공지 정기 수집 (수집 기간/주기는 팀 및 학교 정책 확인 후 설정)
python crawler.py --pages 2 --limit 20 --since 2026-10-01
# 특정 공지 검증 (상세 페이지에서 메타데이터 확인)
# 예시 ID를 대상 공지 ID로 바꿔 실행
python crawler.py --notice academic:10001 --pages 2
# 로컬 문서 확인
python crawler.py --file /path/to/file.hwpx
```

- `--board general academic`: 수집 게시판 (기본 둘 다).
- `--pages`: 게시판당 최대 목록 페이지. `--limit`: 게시판당 상세 수집 건수. `--since`: 게시일 조건. 고정 공지가 섞여 있어 날짜가 오래되었다고 페이지 탐색을 중단하지 않음.
- `--state`, `--output`, `--report`: 저장 경로. 기본 data/ 아래 SQLite, JSONL, 보고서 JSON.
- 로컬 Redis/DB나 LLM 사용료 없이 실행. 상태 DB에서 공지 ID, 파일 해시, ETag/Last-Modified를 이용해 중복 추출과 재처리를 줄입니다. 실제 변경된 파일의 검출을 위해 HTTP 응답을 확인합니다.
- 매 실행 종료 시 JSONL 원자적 교체. 한 공지의 실패는 다른 공지 수집을 막지 않지만 403/429 등 접근 거부/과부하 응답은 중단합니다. 실패는 SQLite 및 보고서에 기록되고 수집 대상에 다시 포함될 때 재시도합니다.
- 미리 수집한 문서만 AI 검색에 사용하도록 권장. 실시간 질문에 학교 홈페이지를 호출하지 않습니다.

## 데이터 계약 (팀 합의 전 내부 형식)
`notices.jsonl` 한 줄당 공지 하나: `id`, `notice_id`, `category`, `title`, `department`, `published_at`, `source_url`, `content`, `tables`, `attachments`, `image_count`, `status`, `content_hash`, `collected_at`, `updated_at`. 첨부의 `source_url`, `filename`, `sha256`, `parse_status`, `extracted.text`, `extracted.units` 및 `warnings`를 함께 전달합니다. PDF는 페이지, HWP/HWPX는 섹션 단위 출처와 표 정보를 보존합니다. `ok`는 기계 추출 성공 신호이지 문서 정답 보증이 아닙니다. `review_required`, `failed`, `unsupported`는 확인·보완이 필요하며 빈 추출을 정상으로 간주하지 않습니다.

## 정확도와 운영 안전
- PDF: 본문 및 감지된 표를 별도 보존. 스캔/그림 또는 불명확한 표는 검수 필요.
- HWP 5.x: OLE BodyText 문단 추출. 검증 가능한 셀 좌표·병합 범위를 복원하며 중첩/불완전 표는 검수 표시, 보호 문서 미지원.
- HWPX: ZIP/XML 섹션, 표 셀의 좌표와 병합 범위 보존. 이미지·도형의 문자는 OCR 검토 필요.
- 주민등록번호 형태·휴대전화·외부 이메일 일부 마스킹(공개 교내 업무 연락처 보존), 목록형 개인정보/학번/이름 등은 자동 마스킹으로 완전 검출할 수 없음. 명단·합격자 발표 등 제목 기반 제외 적용. 실제 배포 전 개인정보 포함 공지 추가 검수 필요.
- 학교 서버 정책 준수: robots.txt 확인, 외부 호스트·로그인·비HTTPS URL 제외, 요청 제한, 재시도 및 다운로드/압축 해제 크기 제한. robots.txt 404/410은 미제공으로 처리하지만 사이트 이용정책/허용 수집량은 학교 측 확인이 필요.
- 문서 내부 문구는 비신뢰 데이터로 취급. 원문 파일/수집 결과는 Git에 커밋하지 않습니다.
- 본선 확장(학생역량관리시스템 등) 및 이미지 OCR, 임베딩은 별도 작업.

## Docker / Railway
```sh
docker build -t kau-crawler .
docker run --rm -v kau-crawler-data:/app/data kau-crawler python crawler.py --pages 1 --limit 4
```
Railway에서는 별도 서비스 및 영구 볼륨을 사용. 크롤링 작업은 실행 후 종료되는 명령이므로 Cron 설정과 영속성·중복 실행 여부를 확인한 뒤 배포합니다. 동시에 여러 크롤러 실행하지 마세요. 배포·정기 실행은 아직 시작하지 않았습니다. 환경변수 예시는 .env.example 참고.

## 검증 보고서
[실제 공지 및 첨부파일 검증 결과](VALIDATION.md)

## v2 — PostgreSQL + pgvector / 정기 갱신

기존 SQLite + JSONL 실행은 유지됩니다. `DATABASE_URL` 환경변수가 있으면 PostgreSQL을 선택하고, `--store postgres`는 접속 설정이 없을 경우 실패합니다. Railway 작업은 JSONL/원문 파일을 생성하지 않고 DB와 집계 실행 기록만 남깁니다.

### 개발 및 DB 연결

PostgreSQL 16 + pgvector가 설치된 DB를 준비하고, 데이터베이스에 확장/스키마 생성 권한을 가진 계정을 연결합니다. 실제 접속 문자열은 Railway 변수 또는 로컬 환경변수로만 설정하고 Git에 커밋하지 않습니다. 초기 실행에서 `CREATE EXTENSION IF NOT EXISTS vector` 및 `crawl` 스키마를 생성합니다.

```sh
# DATABASE_URL은 환경변수로 별도 주입
python crawler.py --store postgres --pages 1 --limit 2 --no-export
# 과거 자료를 제한된 구간 단위로 수집 (학교 수집 정책/기간 합의 후)
python crawler.py --store postgres --start-page 3 --pages 2 --limit 40 --no-export
# 정기 수집 작업 1회 수동 실행
python crawl_job.py
# 네트워크/DB 없는 테스트
python -m unittest -v test_postgres.PureTests
# TEST_DATABASE_URL은 전용 테스트 DB에만 설정
python -m unittest -v test_crawler test_postgres
```

### 데이터 계약

| 테이블 | 역할 |
| --- | --- |
| crawl.notices | 출처 ID + 공지 ID 복합 키, 정제된 본문·메타데이터·파싱 결과(JSONB), 해시·갱신 시각 |
| crawl.files | 출처별 첨부파일 SHA256, HTTP 캐시 정보 및 추출 결과 |
| crawl.chunks | 출처 및 원문 URL, 페이지/섹션 위치, 안정적인 chunk ID와 본문 해시 |
| crawl.embeddings | 모델·차원·chunk 해시별 pgvector 임베딩 |
| crawl.failures / crawl.runs | 실패 재시도 및 집계 실행 이력 |

현재 수집 대상은 `kau-main`의 일반/학사공지뿐입니다. 본선에서는 별도 사이트 어댑터, 허용 호스트, robots 정책을 추가하고 출처별 ID로 격리합니다. 공지 ID가 다른 사이트에서 중복되어도 복합 키가 구분합니다.

검색 후보는 기본적으로 공지 전체가 `ok`일 때만 생성합니다. `review_required`, `privacy_review`, `unavailable`은 검수 대상으로 남기고 검색 후보에서 제거합니다. 이 보수적 기준은 검색 누락을 유발할 수 있으므로 OCR/표와 개인정보 검수 절차를 마련한 뒤 완화해야 합니다. 기존 마스킹은 모든 개인 식별정보 검출을 보장하지 않습니다.

AI 담당자는 `PostgresStore.pending_chunks(model, dimension)`으로 미처리 텍스트를 읽고, 선택한 임베딩 모델의 벡터를 `put_embedding(source_id, notice_id, chunk_id, content_hash, model, values)`로 저장합니다. 변경·삭제된 청크의 기존 임베딩은 무효화되며 잘못된 해시의 늦은 쓰기는 거절합니다. `search(model, values)`는 모델/차원이 동일한 코사인 유사도 후보와 원문 URL을 반환합니다. 데이터 쿼리에 모델별 정확 검색을 먼저 쓰고, 규모와 모델 차원이 확정되면 HNSW 인덱스 및 한국어 키워드 하이브리드 검색을 별도 측정합니다. 임베딩 API/모델 선택 및 생성 코드는 아직 AI 파트와 합의 전입니다.

### Railway 실행

1. 팀 프로젝트에 pgvector 사용 가능한 PostgreSQL 서비스를 만들고 `vector` 확장을 활성화합니다.
2. 이 레포를 별도 crawler 서비스에 연결하고 `DATABASE_URL`은 DB 서비스의 **private reference**로 지정합니다.
3. `railway.json`이 Docker 빌드, `python crawl_job.py` 실행, 3시간 간격 UTC Cron 및 자동 재시작 금지를 지정합니다. 실행 종료 시 연결을 닫습니다. 실제 배포 전 수집 기간 및 요청량을 확정하세요.
4. 기본은 일반/학사 각 최근 2페이지, 최대 40건 (게시판당), 요청 간격 2초, 실패 공지 최대 5건 재시도입니다. `CRAWLER_PAGES`, `CRAWLER_LIMIT`, `CRAWLER_DELAY`, `CRAWLER_RETRY_LIMIT`, `CRAWLER_SINCE`로 조절합니다.
5. 초기 이력은 배치 단위로 별도 수집합니다. 기본 정기 수집은 최근 공지 변경 검출에 집중하므로 오래된 공지 수정·삭제는 별도 재검수/주기적 백필 필요합니다.

PostgreSQL 세션 advisory lock으로 겹치는 크롤러 실행을 방지합니다. 404/410으로 확인된 기존 공지는 검색 후보에서 제외합니다. 기타 일시 장애는 실패 기록을 남기고 재시도하며 마지막 성공 데이터가 남을 수 있습니다. 실제 PostgreSQL 연결, Railway Cron 등록 및 임베딩 생성은 이 커밋에서 실행하지 않았습니다.

- [Railway Cron 문서](https://docs.railway.com/cron-jobs)
- [Railway Config as Code](https://docs.railway.com/config-as-code/reference)

## v3 — 전체 과거 공지 분할 수집 및 신규·수정 감지

**2026-12-28: 운영 최초 공지 20건 수집 성공(v2).** v3는 기존 DB에 테이블을 추가하며 기존 데이터를 삭제하지 않습니다. Railway 스케줄은 서비스 UI에서 관리합니다(코드의 기존 3시간 고정 Cron을 제거해 심사 기간 변경 가능). Docker 기본 실행 명령도 `python crawl_job.py`로 변경했습니다. 운영 DB URL은 비공개 참조를 유지하세요.

### 초기 전체 수집: 동일 crawler 서비스 사용

학교의 이용정책과 허용 요청량을 확인한 뒤, Railway crawler Variables에 다음을 설정합니다. 기존 Cron 작업과 다른 수집 프로세스를 동시에 실행하지 마세요.

```dotenv
CRAWLER_MODE=backfill
CRAWLER_BATCH_PAGES=2
CRAWLER_BACKFILL_DELAY=5
```

- `CRAWLER_SINCE`는 비워야 합니다. 전체 접근 가능한 공개 일반공지/학사공지 수집 범위입니다.
- Settings → Start Command: `python crawl_job.py`, Restart Policy: Never, Cron Schedule: `*/30 * * * *` (UTC). 첫 실행 결과의 요청량·시간 확인 후 배치 크기를 2→5로 조절 가능. 자동 스케줄이 과도하거나 학교 서버 정책에 저촉되면 중지합니다.
- 각 실행은 게시판마다 최대 지정 페이지 수만 처리합니다. 진행은 `crawl.backfill_progress`에 저장되며, 재시작 시 마지막 완료 페이지 다음부터 진행하고 현재 페이지가 중단됐으면 재처리합니다. 같은 공지의 내용 해시와 기본 키로 중복을 방지합니다.
- 첫 번째 목록 순회 종료 후 두 번째 검증 순회에서 페이지 지문을 대조합니다. 페이지 추가·이동·변경이 감지되면 다시 검증합니다. 이미 성공한 동일 목록 항목은 본문/파일 재수집을 생략합니다. 반복 페이지 또는 파싱 오류가 발생하면 임의로 완주 처리하지 않습니다. 반복 마지막 페이지는 실제 사이트 페이지네이션을 확인하기 전까지 중지 상태로 남습니다.
- 로그 `backfill.general/academic.next_page, pass, done`을 확인합니다. 양쪽 done=true는 목록 순회 및 안정성 확인이 끝난 뜻이며, 실패 큐·첨부 검수·누락 여부는 별도 확인할 필요가 있습니다. 정책상 접근 불가, 보안 문서, 미지원 첨부는 완전 수집 보장 대상이 아닙니다.
- 403/429/503이나 robots 거부 시 현재 페이지 체크포인트를 진행시키지 않고 종료합니다. 같은 실패가 계속되면 Cron을 일시 중지하고 학교 요청 허용량과 운영 상황을 확인합니다.

### 초기 수집 종료 후

```dotenv
CRAWLER_MODE=incremental
CRAWLER_PAGES=2
CRAWLER_LIMIT=40
CRAWLER_DELAY=2
CRAWLER_RECHECK_MINUTES=0
CRAWLER_AUDIT_LIMIT=2
CRAWLER_AUDIT_MINUTES=1440
```

평상시 Cron은 `0 */3 * * *`, 제출 직전에는 `*/30 * * * *`, 심사 기간에는 학교 허용량 확인 후 `*/10 * * * *`로 변경합니다. 본문만 수정되거나 파일이 교체되는 경우도 포착하도록 기본값 0에서는 최신 공지마다 조건부 HTTP 요청을 보내고, 서버가 검증자를 지원하지 않으면 본문을 다시 요청합니다. 304에서도 첨부파일을 재검증하고 내용 해시가 같은 청크는 벡터를 보존합니다. 목록 지문이 같고 재검사 시간이 지나지 않은 항목을 생략하는 옵션은 개발 기간에만 사용(심사 기간에는 0 권장). 오래된 공지는 매 실행 최대 2건을 순환 점검하므로 과거 모든 수정 즉시 반영을 보장하지는 않습니다.

### 운영 확인 (읽기 전용 SQL)

```sql
SELECT category,next_page,pass_no,dirty,done,updated_at FROM crawl.backfill_progress WHERE source_id='kau-main';
SELECT category,status,count(*) FROM crawl.notices WHERE source_id='kau-main' GROUP BY 1,2;
SELECT count(*) FROM crawl.failures WHERE source_id='kau-main';
SELECT count(*) FROM crawl.chunks WHERE source_id='kau-main';
```

수집 단계에서는 임베딩 모델/API를 호출하지 않습니다. 벡터 생성 워커는 AI 팀 연동이 별도로 필요합니다. 실제 데이터·DB 비밀번호·접속 URL을 보고서/GitHub에 추가하지 마세요.

### v3.2: targeted attachment recovery (no backfill reset)

- The global cache epoch stays at `1.0.2`. Existing PostgreSQL notices,
  file cache, embeddings and backfill page checkpoints are not reset.
- New capabilities: XLS/XLSX cell extraction without executing formulas or
  macros; PNG/JPEG local Korean/English Tesseract OCR; bounded ZIP inspection
  of PDF/HWP/HWPX/XLS/XLSX members (no filesystem extraction, nested ZIP,
  embedded images or executable members). All newly supported formats remain
  review-only; suspected personal-list content is discarded and marked
  `privacy_review`. Existing PDF/HWP/HWPX failures receive sanitized reason
  codes; damaged/protected/missing originals may remain unresolved.
- During backfill, new heavy formats are marked `deferred` for the targeted
  queue. After each normal batch, the same worker/DB lock processes at most
  `CRAWLER_ATTACHMENT_RETRY_LIMIT` eligible stored attachments (default 2;
  range 0–10; zero disables). It fetches only selected attachment URLs, not
  entire notices or successful siblings. Existing `failed`, newly supported
  `unsupported`, `deferred`, and older-revision `review_required` are
  eligible. `ok` and `privacy_review` are excluded. Failed attempts are
  spaced at least 24 hours apart in this queue, max 3 attempts per revision
  (ordinary changed-notice crawls can still retry); revision-marked review
  results are not repeatedly attempted. Unavailable attachments remain visible
  in operational metadata, not searchable.
- Recovery runs after normal work, not before; skipped when the normal run
  already took 20 minutes; 120-second soft budget between recovery files.
  Individual downloads and document parsing can exceed the soft budget.
  Existing robots, request delay, HTTP stop policies and DB lock still apply.
  Logs show aggregate status and sanitized error codes. No separate service,
  DB URL changes, manual checkpoint reset or shared storage required.
- Railway: retain the current cron, CRAWLER_MODE=backfill, batch size and
  DATABASE_URL. Monitor `attachment_reprocessed`, `attachment_error_types`
  and `backfill.next_page`. If runs approach 30 minutes, use
  `CRAWLER_ATTACHMENT_RETRY_LIMIT=0` temporarily. After historical scan
  finishes, continue incremental crawls and optionally raise the limit
  cautiously. Review required files are not automatically promoted to search.


### v3.3: bounded recovery and aggregate inventory

- Keep `PARSER_VERSION=1.0.2` and existing backfill checkpoints. Attachment
  revision 4 gives existing failed files a new bounded retry budget, without
  reprocessing successful files or already-reviewed revision-3 files.
- Detect actual PDF, HWP, HWPX, XLS and XLSX containers across mismatched
  document extensions; reject ambiguous containers and HTML error pages.
- A 404/410 attachment may check only its own public notice's link metadata:
  retry a unique changed link with the identical filename on a permitted KAU
  HTTPS host. Never guess paths, bypass robots or overwrite successful siblings.
- ZIP directory inspection accepts at most 200 members, keeps the same 80 MiB
  expanded-size cap, rejects encrypted archives, and extracts at most 12
  supported members in memory. Review/privacy controls still apply.
- Each normal scheduled PostgreSQL run adds an `inventory` object to its
  existing run report. This is a bounded read-only snapshot grouped by board,
  with notice counts, attachment status counts, nonempty-text counts and
  notices with searchable chunks. No document content, filenames, URLs or
  identifiers are logged. If the snapshot fails, the crawl outcome is unchanged.
- Strict extraction rate = `ok_with_text / total` for all stored attachment
  entries. Review-only text is separately counted (`review_with_text`), not
  considered searchable success. Privacy, deferred, unsupported and failed
  entries remain in the denominator; no-count case is N/A.
- A permanent missing, encrypted, damaged or privacy-restricted original may
  remain unavailable; no claim of complete recovery is made.


### v3.4: independent safe search chunks

- Notice payload/status, attachment statuses and backfill checkpoints remain
  authoritative and unchanged by the derived-data migration.
- For review-required notices, only independently screened public body text and
  individually OK attachments can produce chunks. Privacy hints in parent
  title/body/tables block the entire review notice; privacy hints in an OK
  attachment block that attachment. Images and unverified attachments are not
  indexed. Privacy, unavailable and failed notices remain excluded.
- Each normal cron adds at most 500 legacy review notices' missing chunks
  within a 45-second soft budget, using a separate additive progress table.
  Existing chunks/embeddings are not deleted or rebuilt by this pass.
  This requires no network requests or original notice updates; subsequent
  normal writes use the same eligibility rules and stable chunk IDs.
- The AI service must also accept review-required notices **only via existing
  screened chunks**, never by directly consuming unreviewed payload text.
  Embeddings and analysis remain the responsibility of the AI worker.
- Run reports expose `chunk_refresh.scanned/chunks_added/done` and
  `inventory.notices_with_body_chunks` / `review_notices_with_chunks` counts
  to verify rollout without querying individual records.


### v3.4: attachment signature and stale-link recovery

- Attachment revision 5 starts a bounded retry budget for failed files while
  keeping the global parser version, successful files, existing revision-3/4
  review results, DB schema and backfill checkpoints. Newly supported DOCX
  files are eligible for the existing queue.
- Detect supported document and image bytes across mislabeled extensions;
  DOCX main-body text, images/OCR and recovered ZIP archives remain review-only.
  Nested archives and ambiguous containers are not recursively extracted.
  Legacy HWP v3, HTML/error responses, protected, oversized and unknown files
  are not coerced into searchable text or given larger resource limits.
- Missing or invalid-signature downloads may look up a unique changed
  same-filename link on the original public notice, using the same HTTPS/robots
  policies. No guessed links. Failed review retries retain their prior
  review-only text and retain the same three-attempt/cooldown budget; a same-byte
  empty retry (including a changed link) does not replace the file cache.
- Monitor sanitized error codes and `attachment_reprocessed` in scheduled runs;
  actual recovery depends on the source files. No guarantee of recovery for
  removed, damaged, protected, legacy or over-limit documents.
