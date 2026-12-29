# 학사톡 API 명세

- 기준일: 2026-12-28
- 서버: FastAPI (`backend/app/main.py`), 배포 주소 `https://ai-team-project-rkd5.onrender.com`
- 자동 문서: 서버 실행 후 `/docs` (Swagger UI), `/openapi.json`
- 모든 요청·응답은 JSON (파일 업로드만 `multipart/form-data`). 문자 인코딩 UTF-8

## 1. 전체 구조

```
브라우저 (frontend/index.html)
  │  X-User-Id: 익명 사용자 ID (UUID, 브라우저 localStorage)   ← 일반 사용자 구분
  │  admin_session 쿠키 (HttpOnly, 서명)                     ← 관리자만
  ▼
FastAPI 서버 (Render)
  ├─ 안전 확인 (safety.py): 위기·욕설 → AI 없이 고정 안내
  ├─ 검색 (retriever.py, BM25): 학교 자료 + 내 자료 중 볼 수 있는 것만
  ├─ 개인정보 가리기 (privacy.py): 외부 AI로 보내는 글에서만
  ├─ 외부 AI 호출 (llm.py): Google Gemini API  ← API 키는 서버 환경변수에만
  └─ 저장 (pg_store.py): Supabase PostgreSQL (서울)
```

## 2. 공통 규칙

### 2-0. 이용 안내

| 항목 | 내용 |
|---|---|
| 인증 | 로그인 없이 쓴다. `X-User-Id` 헤더에 직접 만든 UUID를 넣는다 (2-1) |
| 개인정보 | 질문은 외부 AI(Google Gemini)로 전송된다. 학번·전화번호 등은 가리고 보내지만 문장에 섞인 이름은 가리지 못할 수 있다. 질문과 답변은 DB에 저장되므로 개인정보를 넣지 않는다 |
| 사용량 | 사용자·접속 IP·서비스 전체에 하루 질문 수 제한이 있다. 넘으면 429이고, 한국 시간 자정에 초기화된다 |
| 답변의 한계 | AI 답변은 틀릴 수 있다. 신청 마감·금액은 `sources`의 원문과 학교 공지에서 다시 확인한다 |
| 자료의 한계 | 6개 대학 자료만 다루고 학기마다 내용이 바뀐다. 자료에 없으면 `mode`가 `not_found`다 |
| 속도 | Render 무료 서버라 15분 동안 요청이 없으면 잠든다. 첫 요청은 약 1분 걸릴 수 있다 |
| 문의 | [GitHub Issues](https://github.com/1msuk/AI.TEAM.PROJECT/issues). 공개 게시판이므로 개인정보를 적지 않는다. 학사 문의는 `GET /api/schools`의 학교별 문의처로 한다 |

### 2-1. 인증·권한

| 대상 | 방법 | 실패 시 |
|---|---|---|
| 일반 사용자 | 요청 헤더 `X-User-Id: <UUID>` (브라우저가 처음 접속할 때 만들어 저장) | 400 |
| 관리자 | `POST /api/admin/login` 성공 시 `admin_session` 쿠키 (HttpOnly·Secure·SameSite=Strict, 경로 `/api/admin`). 3시간 활동 없으면, 또는 로그인 8시간 뒤 만료 | 401 |

- 내 자료(업로드한 PDF)는 `X-User-Id`가 같을 때만 조회·검색·삭제된다. 학교 자료는 누구나 읽기만 한다.
- 질문 기록·대시보드는 관리자만 본다 (`/api/admin/*`).

### 2-2. 오류 응답

오류는 모두 같은 모양이다. `detail`은 화면에 그대로 보여 줄 수 있는 한국어 문장이다.

```json
{ "detail": "질문을 입력해 주세요.", "code": "invalid_input", "retryable": false }
```

`code`는 오류 종류, `retryable`은 그대로 다시 보내면 될 수 있는지다 (정의: `backend/app/schemas.py`). 화면은 `retryable`이 `false`면 **다시 보내기** 버튼을 보이지 않는다.

| 상태 | 언제 | 예시 `detail` |
|---|---|---|
| 400 | 입력이 잘못됨 | "질문을 입력해 주세요.", "PDF 파일만 올릴 수 있습니다.", "X-User-Id 헤더에 올바른 사용자 ID(UUID)가 필요합니다." |
| 401 | 관리자 로그인 필요·실패 | "관리자 로그인이 필요해요. (3시간 동안 활동이 없으면 자동으로 로그아웃돼요)" |
| 404 | 없거나 내 것이 아님 | "자료를 찾을 수 없습니다." |
| 405 | 요청 방식이 다름 (예: `/api/ask`를 GET으로 호출) | "이 주소는 GET 요청을 받지 않아요. 사용할 수 있는 방식: POST" |
| 422 | 형식 오류 (필드 누락, 길이 초과 등) | "요청 형식이 맞지 않아요 (확인할 항목: question)." 보낸 값은 되돌려주지 않음 |
| 429 | 하루 질문 제한, 로그인 반복 실패 | "질문은 하루 1000개까지 할 수 있어요. …" |
| 503 | 관리자 계정 미설정 | "관리자 계정이 아직 설정되지 않았어요 (Render 환경변수 ADMIN_USERS)." |
| 500 | 예상하지 못한 서버 오류 | "서버에 문제가 생겼어요. 잠시 후 다시 시도해 주세요." 원인은 서버 로그에만 남김 |

외부 AI 오류(사용량 초과·시간 초과)는 **HTTP 오류가 아니라** `/api/ask`의 `200` 응답에 `"mode": "error"`와 안내 문장으로 온다 (아래 3-1).

### 2-3. 화면의 로딩·오류 처리 (frontend/index.html)

| 상황 | 화면 |
|---|---|
| 질문을 보낸 직후 | 답변 자리에 스피너 + "자료에서 찾는 중…" |
| 6초가 지나도 응답이 없음 | "답변을 정리하는 중이에요…" |
| 18초가 지나도 응답이 없음 | "서버가 쉬고 있었다면 깨우는 데 1분쯤 걸려요. 조금만 기다려 주세요…" (Render 무료 서버) |
| 90초 초과 | 요청을 끊고 "응답이 너무 오래 걸려 멈췄어요. 다시 시도해 주세요." + **다시 보내기** |
| 인터넷 끊김 | "인터넷 연결이 끊겼어요. 연결을 확인한 뒤 다시 시도해 주세요." + **다시 보내기** |
| 서버 연결 실패 | "서버에 연결하지 못했어요. 잠시 후 다시 시도해 주세요." + **다시 보내기** |
| 5xx (Render 502 화면 등) | "서버에 잠시 문제가 생겼어요. 잠시 후 다시 시도해 주세요." + **다시 보내기** |
| 4xx | 서버의 `detail` 문장 그대로. `retryable`이 false라 버튼 없음 |
| 실패한 질문 | 입력창에 다시 넣어 고쳐 보낼 수 있게 함 |
| PDF 올리기 | 스피너 + "텍스트를 추출하고 색인하는 중…", 120초 초과 시 끊음 |
| **취소**를 누름 | 요청을 끊고 "질문을 취소했어요." + **다시 보내기** |
| AI 오류 (`mode: "error"`) | `error.message` 표시. `error.retryable`이면 **다시 보내기**. 앞 대화 맥락에는 넣지 않음 |
| 답을 기다리는 동안 | 지난 시간(초)과 **취소** 버튼 표시, 입력창·전송 버튼을 잠가 중복 전송을 막음 |

## 3. 일반 사용자 API

### 3-1. `POST /api/ask` — 질문하기 (핵심 기능)

요청 헤더: `X-User-Id`, `Content-Type: application/json`

요청 본문

| 필드 | 형식 | 필수 | 설명 |
|---|---|---|---|
| `question` | string | ✓ | 질문. 공백 제외 1~300자 |
| `scope` | string | | `all`(기본, 학교 자료 + 내 자료) / `school` / `mine` |
| `school` | string \| null | | 학교 이름 (`대구가톨릭대`, `경북대`, `영남대`, `계명대`, `대구대`, `금오공대`). 비우면 전체. 질문에 학교 이름이 있으면 그 학교로 바꿈 |
| `history` | array | | 최근 대화, 오래된 것부터 최대 3개 (서버 한도 6). `{"q": 질문, "a": 답변 앞 300자}`. 저장하지 않고 이어지는 질문 이해에만 씀 |

```json
{
  "question": "그럼 복학 신청은 언제야?",
  "scope": "all",
  "school": "대구가톨릭대",
  "history": [
    { "q": "휴학 신청 기간 알려줘", "a": "■ 휴학 신청\n• 학기 개시일 전까지 …" }
  ]
}
```

응답 `200`

| 필드 | 형식 | 설명 |
|---|---|---|
| `answer` | string | 답변. `■ 소제목`, `• 목록` 줄로 정리됨 |
| `sources` | array | 근거. `{document_id, file, page, excerpt}` (근거가 없으면 빈 배열) |
| `found` | boolean | 자료에서 근거를 찾았는지 |
| `mode` | string | `grounded`(자료 근거) / `general`(인사·일반 대화) / `not_found` / `error`(AI 오류) / `crisis`(위기 안내) / `moderated`(부적절한 표현 안내) |
| `school` | string \| null | 이번 질문에 적용한 학교 |
| `lang` | string | `ko` / `en` (영어로 물으면 영어로 답함) |
| `log_id` | integer | 질문 기록 번호. 피드백에 씀 |
| `latency_ms` | integer | 서버 처리 시간 |
| `prompt_version` | string | 예: `v3` |
| `understood` | string | "이렇게 이해했어요" 한 줄 (없으면 빈 문자열) |
| `followups` | string[] | 이어서 물어볼 질문 최대 3개 (`not_found`면 빈 배열) |
| `masked` | string[] | 외부 AI로 보내기 전에 가린 개인정보 종류. 값은 담지 않음 (예: `["학번"]`) |
| `error` | object \| null | `mode`가 `error`일 때만 `{code, message, retryable}` |

```json
{
  "answer": "■ 대구가톨릭대 복학 신청\n• 복학은 학기 개시 전 정해진 기간에 신청합니다 [1]\n• …",
  "sources": [
    { "document_id": "7f0c…", "file": "대구가톨릭대_학사안내.pdf", "page": 4,
      "excerpt": "복학 신청은 매 학기 개시 전 …" }
  ],
  "found": true,
  "mode": "grounded",
  "school": "대구가톨릭대",
  "lang": "ko",
  "log_id": 151,
  "latency_ms": 2140,
  "prompt_version": "v3",
  "understood": "대구가톨릭대 복학 신청 기간",
  "followups": ["복학 신청은 어디서 해?", "휴학 연장은 어떻게 해?", "복학하면 수강신청은 언제야?"],
  "masked": [],
  "error": null
}
```

AI 오류일 때 (`200`)

```json
{ "answer": "지금 AI에 질문이 몰려 답을 만들지 못했어요. 잠시 후 다시 시도해 주세요.",
  "sources": [], "found": false, "mode": "error",
  "error": { "code": "ai_busy", "message": "지금 AI에 질문이 몰려 …", "retryable": true }, "...": "…" }
```

`error.code` 종류는 [README](../README.md#질문-api-요청응답-형식)의 표에 있다. AI 오류로 답을 못 받은 질문은 개인 하루 횟수에서 빼고 전체 한도에는 센다.

오류: 400(빈 질문·300자 초과·잘못된 scope), 422(형식), 429(하루 질문 제한)

### 3-2. `POST /api/feedback` — 답변 평가

```json
{ "log_id": 151, "rating": 1, "comment": "도움이 됐어요" }
```
`rating`: `1`(도움이 됨) / `-1`(아쉬움), `comment` 500자 이내(선택). 응답 `204`. 본인 질문이 아니면 404.

### 3-3. 자료

| 메서드·경로 | 요청 | 응답 |
|---|---|---|
| `GET /api/documents` | 헤더 `X-User-Id` | `[{id, filename, pages, scope: "school"|"user", created_at}]` (학교 자료 + 내 자료) |
| `POST /api/documents` | `multipart/form-data`, 필드 `file` (PDF, 기본 10MB·5개 이하) | `201 {id, filename, pages, scope: "user"}` |
| `DELETE /api/documents/{id}` | 내 자료만 | `204`, 남의 것·학교 자료는 404 |
| `GET /api/documents/{id}/file` | 볼 수 있는 자료만 | PDF 파일 |

### 3-4. 그 밖

| 메서드·경로 | 설명 | 응답 예 |
|---|---|---|
| `GET /api/schools` | 학교 목록과 학사 문의처 | `{"schools": ["경북대", …], "contacts": {"경북대": {"office": "학사과", "phone": "053-…"}}}` |
| `GET /api/popular?school=&limit=5` | 많이 묻는 질문 (여러 사람이 물은 것만, 개인정보 있는 질문 제외) | `{"items": [{"question": "…", "users": 4, "tag": "휴학"}]}` |
| `GET /api/notice` | 공지 배너 | `{"enabled": false}` 또는 `{"enabled": true, "text": "…", "level": "info", "updated_at": "…"}` |
| `GET /api/health` | 서버 상태 | `{"status": "ok", "chunks": 379, "generator": "gemini", "prompt_version": "v3", "verify_answers": false}` |

## 4. 관리자 API (`/api/admin/*`, 로그인 필요)

| 메서드·경로 | 요청 | 응답 |
|---|---|---|
| `POST /api/admin/login` | `{"username": "…", "password": "…"}` | `{"username": "…"}` + 쿠키. 실패 401, 10분에 5번 실패 시 429 |
| `POST /api/admin/logout` | | `204` |
| `GET /api/admin/me` | | `{"username", "notice", "limits", "idle_seconds": 10800}` |
| `PUT /api/admin/notice` | `{"text": "…", "level": "info"|"warn", "enabled": true}` | 저장된 공지 |
| `PUT /api/admin/limits` | `{"daily_question_limit": 1000, "daily_ip_limit": 1000, "daily_total_limit": 1000}` (0 = 제한 없음) | 저장된 제한 |
| `DELETE /api/admin/logs/{id}` | | `204` (질문 기록과 그 피드백 삭제) |
| `GET /api/admin/stats` | | 대시보드 지표 (질문 원문 없음) |
| `GET /api/admin/logs?limit=30` | | 최근 질문·답변·피드백. 사용자 ID 없음, 학번·이메일 가림, 내 자료·상담·부적절 질문은 내용 숨김 |
| `GET /api/admin/collector` | | 외부 API 수집 현황 `{enabled, last_success_at, last_success_count, success_rate_24h, runs_24h, scholarships_total, scholarships_open, open_by_type[], closing_soon[], runs[]}`. SQLite면 `{enabled: false}` ([수집 설계](data-collection.md)) |
| `POST /api/admin/collector/run` | | `202 {requested, request_id}` 지금 다시 수집. SQLite면 `409` |

## 5. 외부 AI API 연결 (Gemini)

| 항목 | 내용 |
|---|---|
| 호출 위치 | 서버만 (`backend/app/llm.py` `GeminiGenerator`). 브라우저는 AI에 직접 연결하지 않음 |
| 주소 | `https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent` |
| 비밀키 | `GEMINI_API_KEY` 환경변수 → 요청 헤더 `x-goog-api-key`. 코드·저장소·브라우저에 없음 |
| 보내는 것 | 지시문(`prompts/v3.txt`), 관련 자료 조각 최대 5개(파일명·쪽·본문), 질문, 최근 대화 3번 |
| 보내지 않는 것 | 사용자 ID, IP, 다른 사용자의 자료·질문 |
| 개인정보 가리기 | 질문·앞 대화·내가 올린 자료 조각에서 이메일·휴대전화·주민번호·카드번호·계좌번호·8자리 이상 숫자(학번 등), 이름표가 붙은 이름·생년월일·주소를 `[이메일]`·`[전화번호]`처럼 바꿔서 보냄 (`privacy.py`). 학교 공식 자료와 연도·학점 같은 짧은 숫자는 그대로 |
| 생각 수준 | 답변·질문 다시 쓰기는 `GEMINI_THINKING_LEVEL`(기본 `low`). 영어 질문 번역은 짧은 작업이라 Gemini 3.1·3.5 Flash-Lite에서는 `minimal` |
| 시간 제한·재시도 | 20초 (`LLM_TIMEOUT_S`). 429·500·502·503·504·연결 오류는 1초, 2.5초 뒤 두 번 더 시도. 시간 초과는 자동으로 다시 부르지 않음 |
| AI를 부르지 않는 경우 | 위기·욕설 표현, 하루 질문 제한 초과, "어떤 자료 있어?", 내 자료 없이 '내 자료' 질문 |
| AI를 끄려면 | `LLM_PROVIDER=none` → 자료 문장 인용 방식, 외부 전송 없음 |

## 6. 서버 환경변수

| 이름 | 설명 | 비밀 |
|---|---|---|
| `GEMINI_API_KEY` | Gemini API 키 | ✓ |
| `DATABASE_URL` | Supabase 연결 문자열 | ✓ |
| `ADMIN_USERS` | 관리자 `아이디:비밀번호해시` 목록 | ✓ (해시) |
| `ADMIN_SECRET` | (선택) 관리자 쿠키 서명 키 | ✓ |
| `LLM_PROVIDER`, `GEMINI_MODEL`, `PROMPT_VERSION` | `gemini`, `gemini-3.5-flash-lite`, `v3` | |
| `DB_BACKEND` | `supabase` / `sqlite` | |
| `DAILY_QUESTION_LIMIT`, `DAILY_IP_LIMIT`, `DAILY_TOTAL_LIMIT` | 하루 질문 제한 기본값 (관리자 화면 값이 우선) | |

비밀값은 Render → Environment에만 둔다. 로컬은 `.env` (`.gitignore`에 있음, 커밋 금지 — CI가 검사). 예시는 [`.env.example`](../.env.example).

## 7. 데이터베이스 (Supabase PostgreSQL)

| 테이블 | 저장하는 것 | 접근 |
|---|---|---|
| `documents` | 자료 정보 (소유자 익명 ID, 범위, 파일명, 쪽 수, 해시) | 서버만 (RLS, 공개 정책 없음) |
| `chunks` | 자료 본문 조각 (검색용) | 〃 |
| `chat_logs` | 질문 기록 (익명 ID, 질문, 답변, 근거, 학교, 응답 시간, 프롬프트 버전) | 〃, 화면에는 관리자 대시보드로만 |
| `feedback` | 👍/👎, 의견 | 〃 |
| `app_settings` | 공지, 질문 제한 | 〃 |

정의: [`database/supabase_schema.sql`](../database/supabase_schema.sql), 코드 지도: [`backend/app/db_common.py`](../backend/app/db_common.py)
