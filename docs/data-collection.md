# 외부 API 자동 수집 — 한국장학재단 학자금 지원정보

- 작성: 2026-12-29 · 운영 Supabase(`ai-team-project`, 서울)에 배포됨
- 한 줄 요약: **Supabase가 1시간마다 공공데이터포털 장학금 API를 불러 검증·저장하고, 관리자 대시보드와 챗봇 답변 근거로 쓴다.**

```
pg_cron (매시 7분)
  └─ public.request_scholarship_collect('cron')            ← Vault에서 주소·호출 토큰을 꺼냄
       └─ pg_net ─▶ Edge Function collect-scholarships     ← 토큰 확인 (틀리면 401)
                      ├─ 사양 문서에서 최신 파일 주소 찾기 (매달 바뀜)
                      ├─ 공공데이터포털 API 호출 (최대 3번 재시도)   ← 인증키: Edge Function Secret
                      ├─ 검증 → 같은 키 합치기 → scholarships에 upsert
                      └─ collect_runs에 성공 여부·건수·오류·시간 기록
pg_cron (매시 37분)
  └─ public.retry_failed_scholarship_collect()             ← 최근 실행이 실패면 최대 2번 다시 수집

Render 서버 (FastAPI)
  ├─ GET  /api/admin/collector      → 대시보드: 최근 수집 시각·건수·24시간 성공률·오류·모집 중 장학금
  ├─ POST /api/admin/collector/run  → '지금 다시 수집' 버튼
  └─ POST /api/ask                  → "지금 신청할 수 있는 장학금?"이면 모집 중 장학금 최대 3개를 근거로 덧붙임
```

## 1. 외부 API 선정

| 항목 | 내용 |
|---|---|
| 서비스 | 공공데이터포털 **한국장학재단_학자금지원정보(대학생)** (데이터 번호 15028252) |
| 내용 | 지자체·민간 장학재단·대학이 대학생에게 주는 장학금: 운영기관, 상품명, 대상, 성적·소득 기준, 지원 내역, 지역 거주 조건, 모집 시작·종료일, 홈페이지 (2026-11 기준 1,925건) |
| 주소 | `https://api.odcloud.kr/api/15028252/v1/uddi:…` (파일이 바뀔 때마다 uddi가 바뀜 → 수집기가 [사양 문서](https://infuser.odcloud.kr/oas/docs?namespace=15028252/v1)에서 최신 `(대학생)_YYYYMMDD`를 골라 씀) |
| 인증 | 공공데이터포털 인증키 (`serviceKey` 쿼리) |
| 갱신 | 원본은 월 1회. 수집은 1시간마다 (과제 조건). 같은 내용이면 덮어쓰기만 되어 데이터가 늘지 않음 |
| 고른 이유 | 학사톡의 장학금 질문에 바로 쓸 수 있음. 학교 PDF에 없는 **외부(지자체·재단) 장학금**과 **모집 기간**을 채워 줌. 무료, 개인정보 없음 |
| 비교한 후보 | 대학알리미(공시 통계라 연 1회·질의응답에 덜 맞음), 커리어넷 학과정보(학사 질문과 거리가 멂) |

## 2. 테이블 (`database/migrations/20261229_scholarship_collector.sql`)

| 표 | 쉽게 말하면 | 주요 칸 |
|---|---|---|
| `scholarships` | 수집한 장학금 | `source_key`(고유 키), 운영기관·상품명, 대상·기준·지원 내역, `apply_start`·`apply_end`, `source_file`(원본 파일 기준일), `raw`(원본), `first_seen_at`·`collected_at` |
| `collect_runs` | 수집 기록 (실행 1번 = 1줄) | `trigger`(cron/manual/retry), `status`(running/success/partial/failed), `started_at`·`finished_at`·`duration_ms`, `fetched`·`valid`·`invalid`·`upserted`, `attempts`(재시도 포함 호출 수), `error`, `retry_of` |

DB 제약: 모집 시작일 ≤ 종료일, 홈페이지는 `http(s)://`만, 상태·방식은 정해진 값만.

## 3. 검증 (Edge Function `supabase/functions/collect-scholarships/lib.ts`)

| 검사 | 처리 |
|---|---|
| 운영기관명·상품명 없음 | 그 줄은 버리고 `invalid`로 셈 (이유별 개수를 `error`에 기록, 상태는 `partial`) |
| 날짜 형식 (`2026-11-01`, `2026.11.1`, `20261101`) | `YYYY-MM-DD`로 통일. 실제 없는 날짜(2월 30일)·`상시`는 비움 |
| 시작일 > 종료일 | 두 날짜를 비움 (잘못된 기간을 안내하지 않게) |
| 홈페이지 | `www.`로 시작하면 `https://` 붙임. `javascript:` 등은 버림 |
| 글자 | 공백 정리, 칸마다 최대 길이, `-`·빈 값은 `null` |

## 4. 1시간마다 자동 실행 (Supabase Cron)

```sql
select jobname, schedule, command, active from cron.job where jobname like 'collect-scholarships%';
-- collect-scholarships-hourly | 7 * * * *  | select public.request_scholarship_collect('cron')
-- collect-scholarships-retry  | 37 * * * * | select public.retry_failed_scholarship_collect()
```
정각을 피해 7분으로 잡았다 (정각에는 다른 예약 작업이 몰려 늦어질 수 있음).

## 5. 중복 저장 방지

- 고유 키 `source_key = sha256(운영기관명|상품명)` (띄어쓰기·대소문자 무시) + `UNIQUE` 제약
- Edge Function이 `upsert(..., { onConflict: "source_key" })`로 저장 → 같은 장학금은 새 줄이 생기지 않고 덮어씀. `first_seen_at`은 처음 본 시각을 유지
- 한 번에 같은 키가 두 줄 들어오면 PostgreSQL이 오류를 내므로, 저장 전에 파일 안에서도 하나로 합침 (`dedupe`)
- 수집이 겹치지 않게: 10분 안에 시작한 `running` 실행이 있으면 새 요청은 건너뜀(409). 대시보드 버튼도 누르면 잠김

## 6. 수집 기록 (`collect_runs`)

모든 실행이 한 줄씩 남는다: 시작·끝 시각, 걸린 시간, 방식, 결과, 받은/저장/버린 건수, API 호출 수, 오류. 오류 문구에서 인증키는 `[가림]`으로 지운다 (`scrub`).

## 7. 재시도와 재수집

| 층 | 규칙 |
|---|---|
| 요청 1개 | 시간 초과(20초)·연결 오류·429·5xx만 최대 3번 (1초, 3초 쉬고). 401·403 같은 인증 오류는 다시 해도 같으니 바로 실패 |
| 여러 쪽 중 일부 실패 | 받은 쪽까지는 저장하고 `partial` |
| 실행 실패 | 매시 37분 `retry_failed_scholarship_collect()`: 최근 실행이 `failed`이고 마지막 성공 뒤 재수집이 2번 미만이면 1번 더 요청 (`trigger=retry`, `retry_of`=실패한 실행). 2번 넘게 실패하면 다음 정시 수집을 기다림 |
| 멈춘 실행 | 15분 넘게 `running`이면 `failed`(시간 초과)로 바꿈 |
| 수동 재수집 | 대시보드 **지금 다시 수집** 버튼 → `POST /api/admin/collector/run` |

## 8. 비밀 값과 권한

| 무엇 | 어디에 | 누가 보나 |
|---|---|---|
| 공공데이터포털 인증키 | Edge Function **Secret** `DATA_GO_KR_SERVICE_KEY` | Edge Function만. DB·저장소·Render에 없음 |
| Edge Function 호출 토큰 | **Vault** `scholarship_collector_token` (마이그레이션이 무작위로 만듦) | DB 함수(`security definer`)만 꺼냄. 함수는 받은 토큰이 맞는지 참/거짓만 확인 (`collector_token_ok`) |
| 프로젝트 주소 | Vault `project_url` | DB 함수만 |

- Edge Function은 `verify_jwt=false`로 배포하고 토큰으로 직접 확인한다 (pg_cron은 사용자 로그인 토큰이 없음). 틀리면 **401**, 수집 기록도 남기지 않음
- **RLS**: `scholarships`, `collect_runs` 모두 RLS 켜짐 + 정책 없음 + `anon`·`authenticated` 권한 회수 → 공개 키로는 읽기·쓰기 불가. 수집 요청 함수 3개도 `anon`·`authenticated` 실행 권한 없음
- 관리자 API(`/api/admin/collector*`)는 관리자 로그인 쿠키가 필요 (없으면 401)

## 9. 관리자 대시보드

대시보드 탭의 **외부 데이터 수집 · 한국장학재단 장학금** 카드
- 지표: 최근 수집 시각(결과), 최근 성공 수집 건수, 24시간 성공률(90% 이상 정상), 모집 중 장학금 수
- 막대: 최근 24번 실행 (높이 = 저장 건수, 색 = 성공·일부·실패)
- 운영기관 구분별 모집 중 장학금 수, 2주 안에 마감되는 장학금
- 최근 8번 실행 표: 시작 시각, 방식(정시·수동·재수집), 결과, 받음/저장, 호출 수, 오류
- **지금 다시 수집** 버튼

## 10. 배포 방법 (처음부터 할 때)

1. **인증키 받기**: data.go.kr 로그인 → "한국장학재단_학자금지원정보" → 오픈API 활용신청 → 마이페이지에서 일반 인증키(Decoding) 복사
2. **DB 만들기**: Supabase SQL Editor에서 먼저 `select vault.create_secret('https://<project-ref>.supabase.co', 'project_url');` 실행 → `database/migrations/20261229_scholarship_collector.sql` 전체 실행 (pg_cron·pg_net 확장, 표, RLS, Vault 토큰, 함수, cron이 한 번에 만들어짐)
3. **함수 배포**: `supabase functions deploy collect-scholarships --no-verify-jwt --project-ref <project-ref>`
4. **인증키 넣기**: `supabase secrets set DATA_GO_KR_SERVICE_KEY=<키> --project-ref <project-ref>` 또는 대시보드 → Edge Functions → Secrets
5. **서버 배포**: 이 PR을 `main`에 머지하면 Render가 다시 배포 (새 환경변수 없음)

## 11. 테스트 절차

| # | 무엇을 | 어떻게 | 기대 결과 |
|---|---|---|---|
| T1 | 단위 테스트 | `deno test supabase/functions/collect-scholarships/lib_test.ts` · `pytest` | 모두 통과 (CI도 자동 실행) |
| T2 | 호출 권한 | SQL: `select net.http_post(url := '<project_url>/functions/v1/collect-scholarships', headers := '{"x-collector-token":"wrong"}'::jsonb);` 뒤 `select status_code from net._http_response order by id desc limit 1;` | **401**, `collect_runs`에 새 줄 없음 ✅ 12-29 확인 |
| T3 | 키 없을 때 | 인증키를 넣기 전 `select public.request_scholarship_collect('manual');` | `collect_runs`에 `failed` + "DATA_GO_KR_SERVICE_KEY … 설정되지 않았습니다" ✅ 12-29 확인 |
| T4 | 정상 수집 | 인증키를 넣고 대시보드 **지금 다시 수집** | 1분 안에 `success`, 받음/저장 약 1,900건 ✅ 12-29 14:35 `success` 1,944건 받음·1,944건 저장, 2.5초, 호출 3번(사양 1 + 2쪽) |
| T5 | 중복 방지 | T4를 한 번 더 | `scholarships` 수가 그대로 (`select count(*) from scholarships;`) ✅ 두 번째 수집 뒤에도 1,944건, 고유 키 1,944개 |
| T6 | 재수집 | 인증키를 일부러 틀리게 바꾸고 수동 수집 → `select public.retry_failed_scholarship_collect();` 두세 번 | 두 번까지 `retry` 실행이 생기고 그 뒤로는 "재수집 한도" |
| T7 | RLS | SQL: `begin; set local role anon; select count(*) from collect_runs; rollback;` | `permission denied` ✅ 12-29 확인 |
| T8 | 자동 실행 | 한두 시간 뒤 대시보드 | 매시 7분에 `정시` 실행이 쌓임 ✅ 12-29 14:07 첫 정시 실행 확인 (키를 넣기 전이라 `failed` 기록) |
| T9 | 챗봇 연결 | "지금 신청할 수 있는 대구 장학금 있어?" | 답변 근거에 🔗 한국장학재단 학자금지원정보, 누르면 장학금 홈페이지 |
| T10 | 끼어들지 않음 | "계명대 성적장학금 기준이 뭐야?" | 학교 자료만 근거 (외부 장학금 없음) |

참고(12-29): 1,944건 중 모집 종료일이 지나지 않은 장학금은 11건이에요(대부분 12-31 마감). 원본이 한 달에 한 번 갱신되므로 1월 초에는 모집 중 장학금이 더 줄었다가, 새 파일이 올라오면 수집기가 다음 정시 수집 때 자동으로 바꿔 받아요.

## 12. 기존 서비스에서 조회·시각화

- **챗봇**: 전체 범위 질문 중 모집 중 장학금을 묻는 말("지금 신청할 수 있는", "외부·재단·지역 장학금", "추천해줘" …)이면, 종료일이 지나지 않은 장학금 중 질문 조건(이공계, 다자녀 …)이 맞고 대구·경북이고 마감이 가까운 순으로 3개를 근거에 덧붙인다 (`backend/app/scholarships.py`). DB는 10분에 한 번만 읽는다. AI에게는 "자료에 적힌 기간·자격만 말하고 기관 홈페이지 확인을 권하라"고 지시한다
- **근거 카드**: PDF 대신 🔗 표시, 누르면 장학금 홈페이지(없으면 공공데이터포털)
- **대시보드**: 9번
- 로컬(SQLite)에서는 수집 표가 없어 이 기능이 꺼져 있고, 대시보드에 안내가 나온다

## 바뀐 파일

| 파일 | 내용 |
|---|---|
| `database/migrations/20261229_scholarship_collector.sql` | 확장, 표 2개, RLS, Vault 토큰, 요청·재수집 함수, cron 2개 |
| `supabase/functions/collect-scholarships/index.ts` · `lib.ts` · `lib_test.ts` | 수집기와 검증 로직, Deno 테스트 |
| `backend/app/scholarships.py` | 질문 판별, 순위, 근거 만들기 |
| `backend/app/pg_store.py` · `store.py` | `open_scholarships`, `collector_status`, `request_collect` |
| `backend/app/service.py` | 장학금 질문에 외부 근거 덧붙이기, 외부 근거는 대시보드에서 가리지 않음 |
| `backend/app/main.py` | `GET /api/admin/collector`, `POST /api/admin/collector/run` |
| `frontend/index.html` · `streamlit_app.py` | 대시보드 수집 카드, 외부 근거 링크 |
| `tests/test_scholarship_collector.py` · `.github/workflows/ci.yml` | 서버 테스트, CI에 Deno 테스트 추가 |
