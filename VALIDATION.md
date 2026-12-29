# 실제 수집 검증 — 2026-12-28 KST

검증 범위: 예선 공개 일반공지·학사공지. 원문 파일과 수집 데이터는 개인정보 및 저작권 고려로 저장소에 커밋하지 않음. 실제 크롤링은 약 2초 이상의 요청 간격으로 소량 수행. robots.txt는 HTTP 404(미제공)로 확인됨. 본 테스트는 정확도/추출 품질 검증이지 전수 수집, 챗봇 정답률 또는 응답 속도 벤치마크가 아님.

## 결과
- 단위 테스트: **14/14 통과** (HTML, HWP 텍스트·표 구조, HWPX 표, URL 제한, robots, 중복/변경 감지, 조건부 요청, 마스킹 등).
- 일반공지·학사공지 1·2페이지 목록: 각 페이지 20건, page 2의 신규 ID 각 20건.
- 실제 상세 수집: **11개 고유 공지** (일반 5, 학사 6). 상세 수집 실패 0건.
- 지원 첨부: **9개 다운로드 및 비어 있지 않은 텍스트 추출**, 실패 0건. 검수 경고 없음 5개, 검수 필요 4개.
- 별도 ZIP 1개는 범위 외로 표시하고 다운받거나 임의 압축 해제하지 않음.

| 형식 | 실제 파일 | 비어 있지 않은 추출 | 구조화한 표 | 검수 필요 |
| --- | ---: | ---: | ---: | ---: |
| PDF | 2 | 2 | 10 | 1 |
| HWP | 4 | 4 | 46 | 2 |
| HWPX | 3 | 3 | 12 | 1 |

표는 감지·구조화된 개수이며 전체 표의 정확성 또는 셀 의미를 수동 검수한 결과는 아님. 텍스트 길이에는 구조화된 표와 본문 간 중복이 있을 수 있음.

## 핵심 검증 사례 (비식별 요약)
- 일반공지 HWP: 표 구조 복원, 중첩표 및 이미지 검수 필요.
- 일반공지 HWP 양식 2개: 텍스트 및 표 추출.
- 학사공지 HWP: 첨부 문서 내 신청 조건 관련 문구 추출, 중첩 표 별도 검수.
- 학사공지 PDF: 두 문서에서 총 10개 표 추출, 이미지 검수 표시.
- 일반·학사공지 HWPX: 총 3개 문서에서 표 추출, 일부 이미지 검수 표시.

실제 공지 ID, 원문 제목, 원문 내용, 개인정보를 제외하고 검증 수행 결과만 기록함. 테스트 코드는 가상의 공지·문서 데이터만 사용함.

재수집에서는 공지별 content_hash를 비교해 동일 데이터는 updated_at을 유지하는지 검증. 파일 해시 및 조건부 요청은 단위 테스트로 확인. 실제 학교 응답에서 304가 항상 제공되는지 보장하지 않음.

## 개발 목표 검토
1. 정확도: 원문·첨부 URL, 날짜, 표, 문서 위치를 보존. 오류·공백·미지원·OCR 필요를 명시하고 개인정보 명단 등은 검수 격리. 남은 핵심: OCR 및 중첩 HWP 표 수동 검증, 질문별 원문 정답 비교, 개인정보 추가 검수.
2. 속도: 사전 수집/로컬 인덱싱용 JSONL. 질문 시 크롤링하지 않음. 챗봇 응답 완료 시간은 AI/BE 통합 후 별도 측정.
3. 비용: AI API 없이 수집·파싱 수행; 해시/HTTP 검증자로 동일 파일의 반복 파싱을 방지. 정기 작업으로 서버 실행시간 절감 가능. Railway 배포 비용·볼륨·Cron은 실제 배포 전 확정.

DB 전달 및 심사용 API는 팀 합의 후 연결. Dockerfile 구성 완료, Docker 데몬 접근 권한 오류 때문에 실제 컨테이너 빌드/실행은 미검증. Railway 배포 또는 정기 실행은 미개시. 운영 전 수집 기간/최대 페이지/주기·개인정보 정책을 확정해야 함.

## v2 코드 검증 — 2026-12-28

- PostgreSQL + pgvector 스키마, 모델 중립 청크·임베딩 입출력 API, 출처 복합 키, 변경 벡터 무효화, DB advisory lock, 실패 이력 및 Cron 1회 작업 구현.
- 새 가상 데이터 테스트 5개 통과 (청크 안정성/변경, 검수 상태 제외, 분할, 벡터 검증, 스케줄 설정).
- PostgreSQL 통합 테스트 2개는 별도 테스트 DB 미설정으로 건너뜀. GitHub Actions에 pgvector 테스트 서비스와 실행 명령을 구성했으나 실제 성공 여부 미확인.
- Python 문법 컴파일 확인. 기존 테스트 재실행은 현재 실행 환경에 의존 패키지가 없고 설치가 불가해 미검증.
- 실제 학교 전체 데이터 수집, Railway 과금 리소스 생성/스케줄 활성화, 임베딩 API 호출은 수행하지 않음.

## v3 검증 범위 (2026-12-28)

- 운영 v2 첫 수집은 공지 20건(일반/학사 각 10), HTTP 요청 38, 공지 실패 0, 첨부 실패 0, 작업 Completed. 첨부 20건 중 정상 11, 검수 4, 미지원 5. 실제 공지 텍스트 및 식별자 제외.
- v3: DB에 게시판별 완료 페이지와 순회 상태 저장, 중단 후 재개, 안정적인 두 번째 목록 순회 검증, 반복 페이지 중단, 목록 지문과 조건부 응답/내용 해시 기반 신규·수정·중복 분류, 오래된 공지 소량 순환 점검, 429 즉시 중단. PostgreSQL 통합 테스트는 격리된 CI 테스트 DB에서만 실행.
- 로컬: Python 구문 검사 및 DB 없는 신규 설정 테스트 통과. 로컬 bs4/실제 테스트 DB 미설치로 전체 테스트는 GitHub Actions에서 확인해야 합니다. v3 운영 DB 배포 및 전체 수집은 아직 검증하지 않았습니다. 페이지네이션이 끝에서 반복될 경우 완주 대신 안전 중단되며 실사이트 확인이 필요합니다.

## v3.1 부분 실패 처리 (2026-12-29)

- 운영 로그: 신규 공지 80건, 요청 160건, 공지 실패 0, 첨부 실패 5(PDF 2/HWP 2/HWPX 1), 일반·학사 다음 페이지 19. 기존 종료 정책은 첨부 실패만 있어도 종료 코드 1을 반환.
- 공지 처리가 성공하고 첨부만 실패한 배치는 partial로 기록하고 종료 코드 0 반환. 실패 큐와 첨부 상태는 유지. 공지 실패·치명적 오류·성공 공지 없이 실패한 배치·명시적 개별 공지 조회 실패는 비정상 종료 유지. 첨부 오류 종류를 안전한 클래스명/HTTP 상태로 집계.
- 실제 실패 파일 원인은 아직 미확인. 재배포 후 로그와 재시도 결과 검증 필요.

## v3.2 — Targeted attachment recovery (synthetic data only)

Changes: unchanged global parser/cache epoch; additive attachment-attempt
table; target only failed/deferred/newly supported unsupported/older review
attachments; preserve successful siblings and checkpoints. New parsers:
XLS/XLSX, PNG/JPEG OCR, bounded ZIP. Known privacy hints discard extracted
content; new formats are review-only. Download/parser reason codes are
sanitized. Default two extra files after the crawl, cooldown/attempt cap.
No production database or school data accessed during development.

Validation: local Python syntax compilation and six dependency-free regression
tests passed. Remote CI is required for dependency-based tests and isolated
PostgreSQL/pgvector integration, including queue filters, cooldown, attempt
cap, and checkpoint retention. OCR invocation is mocked in the parser test;
real Korean OCR quality, Railway image build and live recovery require
post-deployment verification. Local dependency installation unavailable.
