# database · 데이터베이스

**쉽게 말하면:** 자료, 질문 기록, 피드백을 어떤 표에 어떻게 저장하는지 정해 둔 설계도입니다.

## 지금과 나중

| 단계 | 쓰는 데이터베이스 | 위치 |
|---|---|---|
| 지금 (로컬 개발) | SQLite. 설치가 필요 없는 파일 하나짜리 데이터베이스 | 서버를 켜면 `var/app.db` 파일이 자동으로 생김 (저장소에는 안 올라감) |
| 배포 단계 (Day 4 이후) | Supabase (PostgreSQL) | 이 폴더의 `supabase_schema.sql`을 Supabase SQL Editor에 붙여 넣어 실행한 뒤 `.env`에 `DB_BACKEND=supabase`, `DATABASE_URL` 설정 (자세한 순서는 최상위 README의 "Supabase에 연결하기") |

두 곳 모두 표 이름과 칸 이름을 똑같이 맞춰 두었습니다. 그래서 옮길 때 코드 수정이 적습니다.

## 표(테이블) 설명

| 표 이름 | 쉽게 말하면 | 주요 칸 |
|---|---|---|
| `documents` | 올라온 PDF 목록 | 파일명, 쪽수, 누가 올렸는지, 학교 자료인지 내 자료인지 |
| `chunks` | PDF를 잘게 나눈 조각 | 어느 문서의 몇 쪽인지, 조각 글 내용 |
| `chat_logs` | 질문 기록 | 질문, 답변, 찾았는지 여부, 근거, 응답 시간, 프롬프트 버전 |
| `feedback` | 답변 평가 | 어느 답변인지, 도움이 됨(1)/아쉬움(-1), 의견 |
| `scholarships` | 외부 API로 수집한 장학금 (Supabase 전용) | 고유 키, 운영기관·상품명, 모집 기간, 원본 — `migrations/20261229_scholarship_collector.sql` |
| `collect_runs` | 수집 기록 (Supabase 전용) | 방식, 결과, 건수, 오류, 시각 |

```
documents ──1:N──▶ chunks          (문서 하나에 조각 여러 개)
chat_logs ──1:N──▶ feedback        (답변 하나에 평가 기록)
```

## 파일 설명

| 파일 | 내용 |
|---|---|
| `supabase_schema.sql` | Supabase용 표 만들기 명령, 검색 속도를 위한 색인, 보안 규칙(RLS). 여러 번 실행해도 안전 |

로컬 SQLite 표 정의는 `backend/app/store.py` 맨 위 `SCHEMA` 부분에 있습니다. 같은 일을 PostgreSQL로 하는 코드는 `backend/app/pg_store.py`입니다.

## 주의

- `supabase_schema.sql`은 로컬 PostgreSQL 16에서 실행·테스트했습니다. 실제 Supabase에서는 처음 적용한 뒤 Table Editor로 네 표가 생겼는지 확인하세요.
- 모든 표에 RLS를 켜고 정책을 두지 않았습니다. 서버만 DB 비밀번호로 접속해 읽고 쓰고, publishable 키로는 접근할 수 없습니다.
- 사용자 ID(`owner_id`)는 지금 브라우저가 만든 익명 UUID를 글자로 저장합니다. 학교 자료는 `school`입니다.
- 임베딩 검색(pgvector)은 아직 넣지 않았습니다. Day 7~8 실험에서 모델을 정한 뒤 `embedding` 열을 추가합니다.
- Supabase의 secret 키, DB 비밀번호, `DATABASE_URL`은 화면 공유나 저장소에 절대 노출하지 않습니다.
