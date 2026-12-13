# FSS Grade Uploader

축산물원패스(ekape.or.kr)에서 돼지도체 등급판정결과 엑셀을 자동 다운로드하고,
Azure Data Lake Storage(ADLS)에 업로드하는 자동화 도구입니다.
실행 결과는 fss-webapp API로 로그를 전송합니다.

## 동작 흐름

1. 축산물원패스 로그인 (거래증명통합)
2. 돼지도체위임현황 메뉴 진입
3. 판정기간을 어제 날짜로 설정 후 조회
4. 각 행의 등급판정결과 엑셀 다운로드 (기계판정 제외)
5. 다운로드된 엑셀 파일을 ADLS에 업로드
6. 실행 결과 로그를 fss-webapp API로 전송
7. **(자동 소급)** 실패한 대상일을 ADLS 운영 컨테이너 `fss-crawler-ops`의 `state/failed_dates_<kind>.json`에 기록하고, 다음 실행 때 오래된 날짜부터 다시 처리. 14일(`FAILED_DATES_GIVE_UP_DAYS`)이 지나면 포기.
   - Container Apps Job은 실행마다 파일시스템이 초기화되므로 상태를 로컬이 아닌 ADLS에 둔다(연결 문자열이 없으면 로컬 `./state`로 폴백).
   - **오늘 대상일도 실패하면 소급을 생략**(사이트 장애 중 실패만 반복하며 실행 시간을 태우지 않도록). 소급 중 한 날짜라도 실패하면 거기서 멈추고 다음 실행으로 넘김.
   - 실행 시간 예산 `JOB_BUDGET_SEC`(기본 2000초, replicaTimeout보다 작게) 안에서만 재시도 대기·소급을 수행.

위 1~7은 **축평원 위탁(ekape) 잡**(`CRAWL_ONLY=ekape`) 흐름이다. **본장(mainfarm) 잡**(`CRAWL_ONLY=mainfarm`)도 메뉴(등급판정결과 → 돼지도체)와 업로드 컨테이너만 다르고 같은 흐름(재시도·로그 보고·소급)으로 돈다. **대법원 사건검색**은 별도 잡(`CRAWL_ONLY=court`)으로 분리되어 독립 스케줄로 돈다 (아래 별도 섹션).

### 메뉴 이동 실패 대응 (모달 가로채기)

2026-12-04~10 로그인 직후 정체불명 Nexacro 모달(`nexamodaloverlay`)이 상단메뉴 클릭을 가로채 매 실행 `nav_failed`가 났다(본장은 force 클릭이라 클릭이 오버레이에 먹히고 `no_data`로 잘못 보고됨). 현재 동작:
- 메뉴 클릭 전 떠 있는 모달 내용을 로그에 남기고, 모달 안의 `오늘 하루 보지 않기`/`닫기`/`확인` 등을 눌러 정리한 뒤 클릭. 실패하면 3회까지 재시도(마지막은 force).
- 최종 실패 시 **스크린샷(.png)과 모달/화면 텍스트(.json)를 `fss-crawler-ops/diagnostics/`에 저장**하고, 모달 문구와 경로를 `grade_upload_logs.error_message`에 실음.
- 본장은 조회 폼/그리드를 못 찾으면 `search_failed`(실패)로 보고 — 실제 0건(`no_data`)과 구분.

### 재시도 동작 (2단계)

- **잡 단위 재시도**: 다운로드/업로드가 일시적 실패(타임아웃·메뉴이동·조회·업로드 오류)면 **5분 간격으로 최대 2회 재시도**(총 3회 시도). `no_data`(0건)·`partial`(일부 업로드)·`config_missing`(계정 누락)은 재시도하지 않음. 간격/횟수는 `.env`의 `RETRY_INTERVAL_SEC`/`RETRY_MAX`로 조정.
- **일 단위 소급**: 그래도 실패하면 다음 실행 때 자동 재시도(위 7번, 최대 14일).
- **로그 표기**: webapp 로그의 `error_message`에 시도 정보를 함께 보냄. 성공이어도 중간 실패가 있었으면 `(참고) N회 시도 중 M회 실패 후 성공...`으로 남고, 최종 실패는 `[N회 시도 모두 실패] ...`로 기록됨. **성공/실패 판정은 `status` 필드 기준** (error_message 존재 여부로 판단 금지).

> 로그인 페이지 진입은 `domcontentloaded` 기준으로 대기함. (과거 `networkidle`은 Nexacro 백그라운드 통신 때문에 간헐적으로 60초 내 idle에 도달 못 해 타임아웃 발생 → 2026-05-30/06-07 실패. 폐기.)

## 실행 환경

- **운영**: Azure Container Apps Jobs (Consumption, Korea Central) — 환경 `cae-fss-crawler`
- **잡 3개** (이미지 1개 `fsswebappacr/fss-crawler:latest`를 `CRAWL_ONLY`로 분기):
  - `fss-crawler-ekape` — 축평원 위탁(돼지도체위임현황) 다운로드 → `xls-uploader`. cron `0 10,14,23 * * *` (KST 19·23·08), replicaTimeout 2400
  - `fss-crawler-mainfarm` — 축평원 본장(돼지도체) 다운로드 → `mainfarm-uploader`. cron `0 10,14,23 * * *`, replicaTimeout 3000, `JOB_BUDGET_SEC=2600`. 로그는 `grade_upload_logs.job_name=fss-gradeuploader-mainfarm`
  - `fss-crawler-court` — 대법원 사건 진행현황 수집. cron `0 4,9,23 * * *` (KST 13·18·08)
- **인증**: 사용자 할당 identity `id-fss-crawler` (KV `Key Vault Secrets User`, ACR `AcrPull`). 코드의 `DefaultAzureCredential`이 `AZURE_CLIENT_ID`로 이 identity를 사용.
- **시크릿**: Key Vault 참조(`keyvaultref`)로 env에 주입 — 잡 정의에 평문 없음.
- **cron은 UTC 기준** (KST = UTC + 9). 잡은 실행되면 1회 돌고 종료(scale-to-zero), 평소 컴퓨팅 비용 ~0.
- (구) Azure VM(`fss-gradeuploader`)에서 cron+Runbook으로 운영했으나 Container Apps 이관 완료 후 **2026-06-24 VM 및 관련 리소스(VNet/Bastion/NSG/Public IP/Disk/Automation 계정·Runbook/DevTestLab 종료스케줄/VM용 IAM)를 전부 삭제**했다. 현재 운영은 Container Apps Jobs **단독**. 과거 VM 운영 정보(SSH/cron/Runbook 절차)는 git `vm` 브랜치 및 `docs/VM_OPERATIONS.md`(obsolete) 참고.

## 폴더 구조

```
fss-gradeuploader/
├── main.py                # 메인 실행 (CRAWL_ONLY=ekape|court|all 분기; 다운로드→업로드→로그→사건검색→소급)
├── Dockerfile             # Container Apps Job용 이미지 (python-slim + playwright chromium)
├── .dockerignore          # 이미지 빌드 제외 목록 (venv/logs/downloads/.env 등)
├── download_grades.py     # 축산물원패스 다운로드 로직 (KST 컷오프 기반 대상일 산정)
├── upload_grades.py       # ADLS 업로드 로직
├── court_case_search.py   # 대법원 나의사건검색 진행현황 수집 (캡차 OCR)
├── download_mainfarm.py   # 본장(돼지도체) 다운로드 로직 (18시 컷오프, 범위 백필)
├── failed_dates.py        # 실패 날짜 추적 (kind별 record/clear/pending_for_retry)
├── ops_storage.py         # 운영 저장소(ADLS fss-crawler-ops): 실패일 상태 + 진단 스크린샷
├── .env                   # 환경변수 (로그인 정보, ADLS, API 설정)
├── requirements.txt       # Python 패키지 목록
├── downloads/             # 다운로드된 엑셀 파일 (날짜별)
├── state/                 # (로컬 전용) ops_storage 폴백 — 운영은 ADLS fss-crawler-ops
└── logs/                  # 실행 로그
```

## 대법원 나의사건검색 (사건 진행현황 수집)

대법원 나의사건검색(`ssgo.scourt.go.kr`)에서 지정한 사건들의 진행현황을 수집해 fss-webapp으로 전송한다.
(`main.py` → `run_court_crawl()`, **`CRAWL_ONLY=court` 잡으로 별도 실행/별도 cron**)

**동작**
1. Key Vault에서 사건목록(`COURT-CASES`)과 Anthropic 키(`ANTHROPIC-API-KEY`) 로드 — 없으면 조용히 skip
2. 사건별: 법원/년도/사건구분/일련번호/당사자명 입력
3. 자동입력 방지문자(캡차, 6자리 숫자)를 **Anthropic vision으로 OCR** (실패 시 새로고침 후 재시도, 최대 `CAPTCHA_MAX_TRY`회)
4. 진행내용 탭 → **송달결과 '확인' 체크박스 ON**(이걸 켜야 결과 칸에 'O시 도달' 등 송달결과가 표시됨) → 일자별 진행사항/메타/기일 파싱
5. 사건별 스냅샷을 fss-webapp API로 전송. **변동감지·알람은 webapp 책임** (크롤러는 diff 안 함)

> 캡차 OCR은 LLM 호출 1회/시도. 사건 수 × 시도 횟수만큼 Anthropic 비용 발생.

**egress IP 차단 대응 (재실행)**
- 2026-09-07부터 대법원이 Container Apps egress IP 중 `20.196.245.104`, `20.196.245.78`을 TCP 레벨로 차단 → 이 IP로 나간 실행은 전 사건 타임아웃.
- 수집 전에 `check_egress()`로 egress IP(api.ipify.org)가 차단목록(`COURT_BLOCKED_EGRESS_IPS`)에 있거나 `ssgo.scourt.go.kr:443` 연결이 안 되면 **수집/전송 없이 exit 3**.
- 잡 `replicaRetryLimit`에 따라 새 replica로 재실행 → 다른 egress IP로 나가면 정상 수집. (IP 고정/NAT는 비용 때문에 미적용)
- 재시도를 모두 소진하면 해당 회차는 스냅샷 없이 끝나고 잡 실행 상태가 `Failed`로 남는다.

### 설정 위치 (사건검색용)

| 항목 | 권장 위치 | 이유 |
|---|---|---|
| Anthropic 키 | **Key Vault `ANTHROPIC-API-KEY`** (로컬 테스트는 `.env`의 `ANTHROPIC_API_KEY`) | Container Apps는 KV에서 읽음. (구 VM 시절엔 `.env`로 충분했으나 VM 삭제됨) |
| 사건 목록 | **Key Vault `COURT-CASES`** | webapp 관리화면이 써넣고 크롤러가 읽는 **공유 지점**이라 KV 필수 |

- Anthropic 키 해석 순서: **env(`ANTHROPIC_API_KEY`) 우선 → 없으면 KV(`ANTHROPIC-API-KEY`)**. 그래서 `.env`에 넣으면 KV 시크릿을 안 만들어도 동작.
- 사건 목록 해석 순서: **KV(`COURT-CASES`) 우선 → 없으면 env(`COURT_CASES`)** (env는 주로 로컬 테스트용).

`COURT-CASES` 스키마 (배열 각 원소):
```json
[
  { "court": "대전고등법원", "caseNo": "2025나1073", "party": "덕원농장영농조합법인",
    "id": "case-001", "alias": "물품대금 항소심", "enabled": true }
]
```
- 필수: `court`(법원 전체명), `caseNo`(예: `2025나1073`), `party`(당사자명, 본인확인용)
- 선택: `id`(webapp CRUD 키), `alias`(메모), `enabled`(false면 수집 제외)
- `caseNo`는 크롤러가 `^(\d{4})(\D+)(\d+)$`로 년도/사건구분부호/일련번호로 분해

### webapp 전송 계약 (별도 세션에서 webapp 구현 시 참조)

- `POST {FSS_WEBAPP_API_URL}{COURT_PROGRESS_API_PATH}` (기본 `/api/court-case-progress`)
- 헤더: `x-api-key: {FSS_WEBAPP_API_KEY}`
- **사건 1건당 1회 POST.** 바디(스냅샷):
```json
{
  "job_name": "court-case-crawler",
  "case_id": "case-001",
  "court": "대전고등법원", "case_no": "2025나1073", "party": "덕원농장영농조합법인",
  "status": "success",
  "case_name": "[전자]물품대금", "court_dept": "제2민사부(가)...",
  "received_date": "2025-11-06", "final_result": "",
  "progress": [ { "date": "2025-11-10", "content": "...송달", "result": "2025.11.12 도달", "notice": "" } ],
  "hearings": [ { "date": "2026-07-09", "time": "15:30", "type": "변론기일", "location": "제304호 법정", "result": "" } ],
  "crawled_at": "2026-06-12T08:00:00+09:00",
  "error_message": null
}
```
- `status`: `success` | `not_found`(사건/당사자 불일치) | `captcha_failed` | `config_missing` | `error`
- **webapp 책임**: `case_no`(+`court`) 기준으로 직전 스냅샷과 `progress` 비교 → 신규 행 생기면 알람 발송. 크롤러는 매 실행 전체 스냅샷만 push.
- 당사자/대리인 이름은 사이트가 일부 마스킹(`주OOOO`)해서 내려줌 — 정상.

## 배포 (Azure Container Apps)

이미지 빌드/푸시는 ACR에서 직접 (로컬 Docker 불필요):
```bash
az acr build --registry fsswebappacr --image fss-crawler:latest --file Dockerfile .
```
잡(`fss-crawler-ekape`/`fss-crawler-court`)은 이미 생성돼 있고, **코드 변경 시 위 이미지만 재빌드하면 다음 실행부터 자동 반영**된다(잡 재생성 불필요).

### 로컬 개발/테스트
```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
playwright install --with-deps chromium

CRAWL_ONLY=ekape python3 main.py    # 축평원만
CRAWL_ONLY=court python3 main.py    # 사건검색만
TARGET_DATE=2026-03-28 CRAWL_ONLY=ekape python3 main.py   # 특정 날짜 백필
```

## 환경변수 (.env)

```env
# 축산물원패스 로그인
EKAPE_ID=아이디
EKAPE_PW=비밀번호

# Azure ADLS 업로드
AZURE_STORAGE_CONNECTION_STRING=연결문자열
AZURE_STORAGE_CONTAINER=컨테이너명

# headless 모드 (컨테이너에서 true 필수)
CI=true

# Container Apps용 — Key Vault 조회 + 실행 분기/대상일
KEY_VAULT_URL=https://key-for-fssgradeuploader.vault.azure.net/
AZURE_CLIENT_ID=<id-fss-crawler clientId>   # user-assigned identity로 DefaultAzureCredential 인증
CRAWL_ONLY=all                # 잡별 지정: ekape | court | all(기본)
TARGET_DATE_CUTOFF_HOUR=12    # KST 이 시각 이전 실행=어제, 이후=오늘 조회 (기본 12)

# 대법원 나의사건검색
# Anthropic 키는 env 우선 → 없으면 KV(ANTHROPIC-API-KEY). 로컬 테스트는 아래 .env만으로 충분(운영은 KV).
ANTHROPIC_API_KEY=sk-ant-...
# 사건 목록은 KV(COURT-CASES) 우선. 아래 COURT_CASES env는 KV 없을 때(로컬 테스트)만 사용.
#   COURT_CASES=[{"court":"대전고등법원","caseNo":"2025나1073","party":"덕원농장영농조합법인"}]
CAPTCHA_OCR_MODEL=claude-sonnet-4-6   # 캡차 OCR 모델 (기본값)
CAPTCHA_MAX_TRY=4                     # 캡차 재시도 횟수
COURT_PROGRESS_API_PATH=/api/court-case-progress   # webapp 전송 경로

# 잡 단위 재시도 (선택 — 미설정 시 기본 5분 간격 2회)
RETRY_INTERVAL_SEC=300
RETRY_MAX=2

# 실행 로그 전송 (설정된 환경에만 전송, 없으면 건너뜀)
FSS_WEBAPP_API_URL=https://webapp-databricks-dashboard-xxx.azurewebsites.net
FSS_WEBAPP_API_KEY=api키값
FSS_WEBAPP_API_URL_DEV=https://fss-webapp-dev-xxx.azurewebsites.net
FSS_WEBAPP_API_KEY_DEV=api키값
FSS_WEBAPP_API_URL_PRD=https://fss-webapp-prd-xxx.azurewebsites.net
FSS_WEBAPP_API_KEY_PRD=api키값
```

## 운영 (Azure Container Apps)

### 수동 실행

```bash
az containerapp job start -n fss-crawler-ekape -g rg_dukwon   # 축평원
az containerapp job start -n fss-crawler-court -g rg_dukwon   # 사건검색
```
webapp 등에서 REST로 트리거: `POST .../Microsoft.App/jobs/{잡이름}/start?api-version=2024-03-01` (ARM 토큰 + 권한 `Container Apps Jobs Operator`).
특정 날짜 백필은 start 본문의 템플릿 오버라이드로 `TARGET_DATE` env를 덮어쓰면 된다(그 날짜 1회만, 자동 소급 스킵).
본장은 `MAINFARM_START_DATE`/`MAINFARM_END_DATE`로 범위 백필 가능(1회 조회, 실패일 추적 안 함).

### 위임현황 과거 데이터 소급 (연도별)

`EKAPE_START_DATE`/`EKAPE_END_DATE`를 주면 ekape 잡이 평상 크롤 대신 `backfill_ekape.py`를 돈다.
- 위임현황 화면은 위임 1건이 1행이고, 등급판정결과 버튼이 **조회 기간 전체**를 농가별 파일 하나로 내려준다.
- 파일 안 날짜는 MMDD 뿐이고 연도는 머리글의 조회 시작일에서 온다. **조회 기간이 해를 넘기면 뒤 해의 자료가 앞 해로 적재된다** → 구간을 항상 연도 안에서 자른다(`EKAPE_BACKFILL_CHUNK_MONTHS`, 기본 12).
- 연 단위 조회는 응답이 14~85초 걸린다. 조회 요청(`selectMndtMngmPig.do`) 응답을 기다린 뒤 행을 읽는다.
- 업로드는 `EKAPE_BACKFILL_CONTAINER`(기본 `xls-backfill`). 평상 컨테이너(`xls-uploader`)로는 올리지 않는다 — webapp 이 파일마다 즉시 ETL·발송 hook 을 돌리기 때문.
- 받은 목록(농가·집계 두수·파일 행 수·월별 행 수)은 `fss-crawler-ops/backfill/ekape_manifest.json`. 이미 받은 위임번호는 다시 받지 않는다(`EKAPE_BACKFILL_REDO=true`로 강제). `EKAPE_BACKFILL_DRY_RUN=true`는 조회만 한다.
- 현재 위임이 살아 있는 농가만 화면에 나온다. 위임이 끝난 농가의 과거 자료는 이 화면에서 받을 수 없다.

### 본장(돼지도체) 과거 데이터 소급

`MAINFARM_BACKFILL_START_DATE`/`MAINFARM_BACKFILL_END_DATE`를 주면 mainfarm 잡이 평상 크롤 대신 `backfill_mainfarm.py`를 돈다.
- 본장 화면은 (도축일·판정일·작업장·출하자) 1건이 1행이고, 행마다 상세 팝업에서 파일 하나를 받는다. 기본은 한 달씩 조회한다(`MAINFARM_BACKFILL_CHUNK_MONTHS`).
- 같은 이름의 그리드(`grdGradeJudgeRst`)가 소도체 창(`winSN00030100`)에도 있다. 돼지도체 창(`winSN00030200`)으로 한정해서 찾는다.
- 조회 요청(`selectGradeJudgeRstPigList.do`)이 끝난 뒤 행을 읽고, 행은 '모든 칸 글자가 같은 줄'로 찾는다. 받은 파일의 작업장명·판정일자가 행과 다르면 올리지 않는다.
- 업로드는 `MAINFARM_BACKFILL_CONTAINER`(기본 `mainfarm-backfill`). 평상 컨테이너(`mainfarm-uploader`)로는 올리지 않는다.
- 행별 결과(화면 전체두수·파일 행 수)는 `fss-crawler-ops/backfill/mainfarm_manifest_YYYY.json`. 한 번 실행이 예산(`JOB_BUDGET_SEC`) 안에 못 끝나면 같은 env 로 다시 실행하면 이어받는다(`MAINFARM_BACKFILL_REDO=true`로 강제 재수집).

> ⚠️ CLI `--env-vars` 오버라이드는 컨테이너 env를 통째로 교체하므로 기존 env(시크릿 `secretref:` 포함)를 모두 다시 넘긴다. 예:
> ```bash
> az containerapp job start -n fss-crawler-ekape -g rg_dukwon --container-name fss-crawler-ekape \
>   --image fsswebappacr-htfqb7h3b0gubtgu.azurecr.io/fss-crawler:latest --cpu 1.0 --memory 2Gi \
>   --env-vars CI=true CRAWL_ONLY=ekape KEY_VAULT_URL=https://key-for-fssgradeuploader.vault.azure.net/ \
>     AZURE_CLIENT_ID=<clientId> FSS_WEBAPP_API_URL=https://fss.dukwonfarm.com AZURE_STORAGE_CONTAINER=xls-uploader \
>     AZURE_STORAGE_CONNECTION_STRING=secretref:adls-conn FSS_WEBAPP_API_KEY=secretref:webapp-key \
>     FSSWEBAPP_ALERTS_URL=https://fss.dukwonfarm.com/api/alerts/fire FSSWEBAPP_ALERTS_KEY=secretref:alerts-key \
>     TARGET_DATE=2026-12-04
> ```

### 스케줄(cron) 확인/수정

```bash
# 확인
az containerapp job show -n fss-crawler-ekape -g rg_dukwon \
  --query "properties.configuration.scheduleTriggerConfig.cronExpression" -o tsv
# 수정 (cron은 UTC 기준! KST = UTC+9)
az containerapp job update -n fss-crawler-ekape -g rg_dukwon --cron-expression "0 10,14,23 * * *"
```
REST는 PATCH `.../jobs/{이름}` — `Microsoft.App/jobs/write`(=`Container Apps Jobs Contributor`) 권한 필요.

### 시크릿 (Key Vault 참조)

비밀 env는 Container Apps secret이 **Key Vault를 참조**(잡 정의에 평문 없음). KV 시크릿명 → env 매핑:

| Key Vault 시크릿 | 주입 env | 사용 잡 |
|---|---|---|
| `AZURE-STORAGE-CONNECTION-STRING` | `AZURE_STORAGE_CONNECTION_STRING` | ekape, mainfarm |
| `FSS-WEBAPP-API-KEY` | `FSS_WEBAPP_API_KEY` | ekape, mainfarm, court |
| `FSSWEBAPP-ALERTS-KEY` | `FSSWEBAPP_ALERTS_KEY` | ekape, mainfarm |
| `EKAPE-ID` / `EKAPE-PW` | (코드가 KV 직접 read) | ekape, mainfarm |
| `COURT-CASES` / `ANTHROPIC-API-KEY` | (코드가 KV 직접 read) | court |

KV 시크릿 추가/변경은 `Key Vault Secrets Officer` 권한 필요(포털 또는 `az keyvault secret set`).

## 실행 확인 (로그)

stdout은 Log Analytics 워크스페이스 **`workspace-rgdukwonOOn9`**(customerId `a8259b62-bf87-48f5-9b5e-08a5998d0ef7`, 환경 `cae-fss-crawler`에 연결된 것)의 `ContainerAppConsoleLogs_CL` 테이블로 수집된다. (같은 RG의 `workspace-rgdukwon9TDH`는 이 환경과 무관)
```bash
WS=$(az containerapp env show -n cae-fss-crawler -g rg_dukwon \
  --query "properties.appLogsConfiguration.logAnalyticsConfiguration.customerId" -o tsv)
az monitor log-analytics query --workspace $WS --analytics-query \
  "ContainerAppConsoleLogs_CL | where TimeGenerated > ago(1h) | where ContainerGroupName_s startswith 'fss-crawler' | project TimeGenerated, ContainerGroupName_s, Log_s | sort by TimeGenerated asc"
```
> Windows에서 `az ... query`는 한글이 cp949로 깨진다(컨테이너 로그 자체는 UTF-8로 정상). 한글 로그는 `tools/la-query.ps1 -Workspace a8259b62-bf87-48f5-9b5e-08a5998d0ef7 -Query "<KQL>" -OutFile out.txt`로 받아 볼 것.
실행 이력/상태:
```bash
az containerapp job execution list -n fss-crawler-ekape -g rg_dukwon -o table
```
> 신규 워크스페이스는 첫 로그 인제스트가 5~10분 지연될 수 있다. 실행 성공/데이터 적재 여부는 fss-webapp 로그(등급/사건현황)로도 확인 가능.

## 문제 해결

### 로그인 타임아웃 (`Page.goto: Timeout ...`)
- 잡 단위 재시도(5분×2)가 자동으로 한 번 더 시도하므로 일시적 지연은 자체 복구됨. 로그에서 `[시도 n/3]` 확인.
- 계속 실패 시: Key Vault `EKAPE-ID`/`EKAPE-PW`(로컬은 `.env`) 확인, `curl -I https://www.ekape.or.kr`로 네트워크 확인.
- 지금도 재현되는지 단독 점검:
  ```bash
  python3 -c "from playwright.sync_api import sync_playwright as S;pg=S().start().chromium.launch(headless=True).new_context().new_page();pg.goto('https://www.ekape.or.kr/kapecp/ui/kapecp/fastLogin.jsp',wait_until='domcontentloaded',timeout=60000);print('OK')"
  ```

### venv 꼬임 (deactivate 후 재생성)
```bash
deactivate
rm -rf venv
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
playwright install --with-deps chromium
```
