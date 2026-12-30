-- =====================================================================
-- 근거형 문서 질의응답 서비스: Supabase(PostgreSQL) 스키마
--
-- 적용 방법: Supabase 대시보드 > SQL Editor > New query 에 이 파일 전체를 붙여 넣고 Run.
--           여러 번 실행해도 안전하다 (if not exists).
-- 로컬 SQLite 저장소(backend/app/store.py)와 같은 테이블·열 이름을 쓴다.
--
-- 접근 방식:
--   서버(backend/app/pg_store.py)가 DATABASE_URL로 DB에 직접 접속해 읽고 쓴다.
--   "내 자료만 보기" 같은 사용자 구분은 서버 코드가 owner_id로 처리한다.
--   브라우저는 DB에 직접 접속하지 않는다. 그래서 RLS를 켜고 정책을 하나도 만들지 않는다.
--   → publishable(anon) 키로는 이 테이블들을 읽지도 쓰지도 못한다 (안전한 기본값).
--
-- 사용자 ID: 지금은 브라우저가 만든 익명 UUID(X-User-Id)를 owner_id에 텍스트로 저장한다.
--           학교 기본 자료의 owner_id는 'school'이다.
-- =====================================================================

-- ---------- 문서 ----------
create table if not exists documents (
  id          uuid primary key default gen_random_uuid(),
  owner_id    text not null,                       -- 'school' 또는 사용자 UUID
  scope       text not null check (scope in ('school', 'user')),
  filename    text not null,
  pages       integer not null check (pages > 0),
  sha256      text not null,
  created_at  timestamptz not null default now(),
  unique (owner_id, sha256)
);
create index if not exists idx_documents_owner on documents (owner_id);

-- ---------- 문서 조각 (검색 단위) ----------
-- 지금 검색은 서버 메모리의 BM25로 한다. 임베딩 검색을 붙일 때(Day 7~8 실험)
-- pgvector 확장과 embedding 열을 추가한다. 차원은 고른 임베딩 모델에 맞춘다.
create table if not exists chunks (
  id           bigint generated always as identity primary key,
  document_id  uuid not null references documents(id) on delete cascade,
  page         integer not null,
  chunk_index  integer not null,
  content      text not null
);
create index if not exists idx_chunks_document on chunks (document_id);

-- ---------- 질문 로그 ----------
create table if not exists chat_logs (
  id              bigint generated always as identity primary key,
  created_at      timestamptz not null default now(),
  owner_id        text not null,
  scope           text not null,
  user_input      text not null check (char_length(user_input) <= 2000),
  ai_output       text,
  found           boolean not null,
  sources_json    jsonb not null default '[]'::jsonb,
  latency_ms      integer not null check (latency_ms >= 0),
  prompt_version  text not null,
  generator       text not null,
  verified        boolean,
  error           text,
  answer_mode     text,          -- grounded(자료 근거) / general(일반 대화) / not_found / error
  school          text           -- 질문에 적용한 학교 (많이 묻는 질문 집계용). 전체 학교면 null
);
-- 이 열이 생기기 전에 스키마를 실행한 DB도 다시 실행하면 열이 추가된다
alter table chat_logs add column if not exists answer_mode text;
alter table chat_logs add column if not exists school text;
create index if not exists idx_chat_logs_school_mode on chat_logs (school, answer_mode, created_at desc);
create index if not exists idx_chat_logs_created_at on chat_logs (created_at desc);
create index if not exists idx_chat_logs_prompt_version on chat_logs (prompt_version);

-- ---------- 피드백 (같은 사용자가 다시 누르면 마지막 선택으로 바뀜) ----------
create table if not exists feedback (
  id          bigint generated always as identity primary key,
  log_id      bigint not null references chat_logs(id) on delete cascade,
  owner_id    text not null,
  rating      smallint not null check (rating in (1, -1)),
  comment     text,
  created_at  timestamptz not null default now(),
  unique (log_id, owner_id)
);
create index if not exists idx_feedback_log_id on feedback (log_id);

-- ---------- 관리자 설정 (공지 배너, 하루 질문 제한). 서버가 시작할 때도 없으면 만든다 ----------
create table if not exists app_settings (
  key         text primary key,
  value       text not null,
  updated_at  timestamptz not null default now(),
  updated_by  text
);

-- ---------- 콘텐츠 제작 Agent 결과 (장학금 소식, 12-30). 서버가 시작할 때도 없으면 만든다 ----------
create table if not exists content_posts (
  id             bigserial primary key,
  created_at     timestamptz not null default now(),
  created_by     text not null,
  trigger        text not null,
  status         text not null check (status in ('pending', 'published', 'rejected', 'skipped', 'failed')),
  mode           text not null,
  item_count     integer not null default 0,
  payload_json   text not null default '{}',
  trace_json     text not null default '[]',
  decided_at     timestamptz,
  decided_by     text,
  decision_note  text
);
create index if not exists idx_content_posts_created_at on content_posts (created_at);

-- ---------- RLS: 켜고, 정책은 만들지 않는다 ----------
alter table documents enable row level security;
alter table chunks    enable row level security;
alter table chat_logs enable row level security;
alter table feedback  enable row level security;
alter table app_settings enable row level security;
alter table content_posts enable row level security;
